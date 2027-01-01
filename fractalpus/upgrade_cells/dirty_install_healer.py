"""Self-healing orchestrator for dirty Fractalpus installs (#3271).

Handles:
1. Split-brain multi-Python & site-packages conflicts / pip debris.
2. Stale ``fractalpus mcp serve`` daemon detection & exact numeric PID recycling.
3. Stale ``.ops/fractalpus.lock.json`` reconciliation against authoritative repo metadata.
4. ``hooks.json`` bare ``python``/``python3`` repair to quoted absolute ``sys.executable``.
5. Resilient shadow plugin eviction (with ``dry_run`` and graceful ``WinError 3`` no-op).
6. Post-heal ``fractalpus doctor`` verification.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import site
import subprocess
import sys
import sysconfig
import tempfile
import time
from typing import Any

from fractalpus.plugin_recovery import is_link
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.activation_receipt import (
    probe_all_local_pythons,
    read_activation_receipt,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    is_missing_path_error,
    is_transient_lock_error,
)
from fractalpus.upgrade_cells.stale_egg_info_eviction import (
    evict_stale_untracked_egg_info_dirs,
)

try:
    from fractalpus.doctor_cells.locks import _DEBRIS_RE as _PIP_DEBRIS_RE
except Exception:
    _PIP_DEBRIS_RE = re.compile(
        r"^(?:~+ractalpus-.*\.dist-info|~-fractalpus-.*\.(?:dist-info|egg-info))$",
        re.IGNORECASE,
    )

try:
    from fractalpus.doctor_cells._common import DEFAULT_UPGRADE_LOCK_NAME
except Exception:
    DEFAULT_UPGRADE_LOCK_NAME = "fractalpus-upgrade.lock"

try:
    from fractalpus.doctor_cells.env_parity import LOCKFILE_VERSION_KEYS
except Exception:
    LOCKFILE_VERSION_KEYS = (
        "installed_version",
        "version",
        "fractalpus_version",
        "plugin_version",
    )

_DIST_EGG_RE = re.compile(
    r"^fractalpus-(?P<ver>\d[0-9A-Za-z._+-]*?)(?:-py\d[\d.]*)?\.(?:egg|egg-info|dist-info)$",
    re.IGNORECASE,
)
_PYPROJECT_PROJECT_SECTION_RE = re.compile(
    r"(?ms)^\[project\]\s*(.*?)(?=^\[|\Z)"
)
_PYPROJECT_NAME_RE = re.compile(
    r'(?m)^\s*name\s*=\s*["\']([^"\']+)["\']'
)
_PYPROJECT_VERSION_RE = re.compile(
    r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']'
)
_BARE_PYTHON_CMD_RE = re.compile(
    r'^(?P<lead>\s*)(?P<exe>python3?)(?P<tail>(?:\s+.*)?)$',
    re.IGNORECASE,
)
_SELF_QUERY_RE = re.compile(
    r"\b(?:Get-CimInstance|Get-WmiObject|Win32_Process)\b",
    re.IGNORECASE,
)
_SEMVER_KEY_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(dev|a|alpha|b|beta|rc|c|pre|preview)(\d*))?(.*)$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_version_key(ver: str) -> Any:
    text = str(ver or "").strip()
    try:
        from packaging.version import Version

        parsed = Version(text)
        return (1, parsed)
    except Exception:
        pass
    m = _SEMVER_KEY_RE.match(text)
    if not m:
        return (0, 0, 0, 0, -1, 0, text)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_label = (m.group(4) or "").lower()
    pre_num = int(m.group(5)) if m.group(5) else 0
    rest = m.group(6) or ""
    if not pre_label and not rest.startswith("-"):
        # Stable release sorts above prereleases.
        rank = 4
    elif pre_label in ("rc", "c", "pre", "preview"):
        rank = 3
    elif pre_label in ("b", "beta"):
        rank = 2
    elif pre_label in ("a", "alpha"):
        rank = 1
    elif pre_label == "dev":
        rank = 0
    else:
        rank = 0
    return (0, major, minor, patch, rank, pre_num, rest)


def _write_bytes_atomic(
    path: Path,
    content: bytes,
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    expected_bytes: bytes | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    attempts = max(1, int(max_attempts))
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            if expected_bytes is not None:
                if path.read_bytes() != expected_bytes:
                    raise RuntimeError("concurrent_modification_before_write")
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except OSError as exc:
                if not is_transient_lock_error(exc) or attempt >= attempts:
                    raise
                last_exc = exc
                if retry_delay_s > 0:
                    time.sleep(retry_delay_s)
        if last_exc is not None:
            raise last_exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _write_json_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> None:
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    _write_bytes_atomic(path, raw, max_attempts=max_attempts, retry_delay_s=retry_delay_s)


def _is_fractalpus_pyproject(repo_root: Path) -> bool:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    sec = _PYPROJECT_PROJECT_SECTION_RE.search(text)
    if not sec:
        return False
    m = _PYPROJECT_NAME_RE.search(sec.group(1))
    return bool(m and m.group(1).strip().lower() == "fractalpus")


def _read_authoritative_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        if not _is_fractalpus_pyproject(repo_root):
            return ""
        try:
            text = pyproject.read_text(encoding="utf-8")
            sec = _PYPROJECT_PROJECT_SECTION_RE.search(text)
            search_text = sec.group(1) if sec else text
            m = _PYPROJECT_VERSION_RE.search(search_text)
            if m and m.group(1).strip():
                return m.group(1).strip()
        except OSError:
            pass
    for rel in (
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        "plugin.json",
    ):
        cand = repo_root / rel
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                name = str(data.get("name") or "").strip().lower()
                if name and name != "fractalpus":
                    continue
                ver = str(data.get("version") or "").strip()
                if ver:
                    return ver
            except (OSError, ValueError, TypeError):
                pass
    return ""


def _read_git_head_sha(repo_root: Path) -> str:
    if not (repo_root / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _is_path_under(child: Path, parent: Path) -> bool:
    try:
        child_r = child.resolve()
        parent_r = parent.resolve()
    except OSError:
        return False
    return child_r == parent_r or parent_r in child_r.parents


def _discover_site_packages_dirs(
    site_packages_dirs: list[Path | str] | None,
    plugins_dir: Path | str | None = None,
    *,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> list[Path]:
    if site_packages_dirs is not None:
        return [Path(p) for p in site_packages_dirs]
    seen: set[str] = set()
    out: list[Path] = []
    isolate_home = False
    resolved_home: Path | None = None
    if home_dir is not None:
        try:
            resolved_home = Path(home_dir).expanduser().resolve()
            isolate_home = resolved_home != Path.home().resolve()
        except OSError:
            isolate_home = False

    allowed_roots: list[Path] = []
    if isolate_home and resolved_home is not None:
        allowed_roots.append(resolved_home)
        if plugins_dir is not None and _is_path_under(Path(plugins_dir), resolved_home):
            allowed_roots.append(Path(plugins_dir))
        if repo_root is not None and _is_path_under(Path(repo_root), resolved_home):
            allowed_roots.append(Path(repo_root))

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        p = Path(raw)
        if isolate_home and allowed_roots:
            if not any(_is_path_under(p, root) for root in allowed_roots):
                return
        key = os.path.normcase(str(p))
        if key in seen:
            return
        seen.add(key)
        out.append(p)

    try:
        from fractalpus.doctor_cells._common import _site_packages_dirs

        resolved_plugins = (
            Path(plugins_dir)
            if plugins_dir is not None
            else (Path.home() / ".gemini" / "config" / "plugins")
        )
        for sp in _site_packages_dirs(resolved_plugins):
            _add(sp)
    except Exception:
        pass

    try:
        paths = sysconfig.get_paths()
        _add(paths.get("purelib"))
        _add(paths.get("platlib"))
    except Exception:
        pass

    try:
        for sp in site.getsitepackages():
            _add(sp)
    except Exception:
        pass

    try:
        _add(site.getusersitepackages())
    except Exception:
        pass

    return out


def _default_remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def remove_path_resilient(
    path: Path | str,
    *,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    remove_fn: Callable[[Path], Any] | None = None,
    on_lock_callback: Callable[[BaseException], Any] | None = None,
) -> dict[str, Any]:
    """Remove a file or directory with bounded retry on transient lock errors.

    Missing-path errors (``FileNotFoundError``, ``WinError 2/3``, ``ENOENT``)
    are treated as clean no-ops.
    """
    target = Path(path)
    remover = remove_fn if remove_fn is not None else _default_remove_path
    attempts = max(1, int(max_retries))
    lock_callback_fired = False
    last_exc: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            remover(target)
            return {
                "ok": True,
                "path": str(target),
                "removed": True,
                "already_missing": False,
                "attempts": attempt,
            }
        except Exception as exc:
            if is_missing_path_error(exc):
                if not target.exists() and not is_link(target):
                    return {
                        "ok": True,
                        "path": str(target),
                        "removed": False,
                        "already_missing": True,
                        "attempts": attempt,
                    }
                return {
                    "ok": False,
                    "path": str(target),
                    "removed": False,
                    "already_missing": False,
                    "source_still_exists": True,
                    "attempts": attempt,
                    "error": str(exc) or type(exc).__name__,
                }
            if not is_transient_lock_error(exc):
                return {
                    "ok": False,
                    "path": str(target),
                    "removed": False,
                    "already_missing": False,
                    "attempts": attempt,
                    "error": str(exc) or type(exc).__name__,
                }
            last_exc = exc
            if (
                on_lock_callback is not None
                and not lock_callback_fired
                and attempt < attempts
            ):
                lock_callback_fired = True
                try:
                    on_lock_callback(exc)
                except Exception:
                    pass
            if attempt < attempts and retry_delay_s > 0:
                time.sleep(retry_delay_s)

    return {
        "ok": False,
        "path": str(target),
        "removed": False,
        "already_missing": False,
        "attempts": attempts,
        "error": str(last_exc) if last_exc is not None else "transient lock error",
    }


def _default_list_mcp_processes() -> list[dict[str, Any]]:
    from fractalpus.release_activation_gate import _default_list_mcp_processes as _gate_list

    return list(_gate_list() or [])


def _default_kill_pid(pid: int) -> bool:
    numeric_pid = int(pid)
    if numeric_pid <= 0:
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["taskkill", "/PID", str(numeric_pid), "/F"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return proc.returncode == 0
        os.kill(numeric_pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _normalize_scope_path(raw: Path | str) -> str:
    text = os.path.normcase(os.path.normpath(str(raw))).replace("\\", "/").rstrip("/")
    return text.lower() if os.name == "nt" else text


def _build_ownership_prefixes(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
) -> list[str]:
    prefixes: list[str] = []
    seen: set[str] = set()

    def _add(raw: Path | str | None) -> None:
        if not raw:
            return
        norm = _normalize_scope_path(raw)
        if not norm or norm in seen:
            return
        seen.add(norm)
        prefixes.append(norm)

    if repo_root is not None:
        _add(repo_root)
    if plugins_dir is not None:
        _add(plugins_dir)
    if site_packages_dirs is not None:
        for sp in site_packages_dirs:
            _add(sp)
    return prefixes


_EXPLICIT_REPO_ARG_RE = re.compile(
    r"""--repo(?:-root)?(?:=|\s+)(?:"([^"]+)"|'([^']+)'|(\S+))""",
    re.IGNORECASE,
)


def _extract_exe_token(cmdline: str) -> str:
    text = str(cmdline or "").strip()
    if not text:
        return ""
    if text[0] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        if end != -1:
            return text[1:end]
        return text[1:]
    return text.split(None, 1)[0]


def _cmdline_matches_ownership(
    cmdline: str,
    ownership_prefixes: list[str],
    *,
    target_repo_root: Path | str | None = None,
    interpreter_paths: list[str] | None = None,
    proc_cwd: str = "",
) -> bool:
    """Fail-closed allowlist ownership check (no parent-prefix/substring matching).

    A process is owned ONLY if:
    (a) an explicit ``--repo`` / ``--repo-root`` flag resolves to exact ``target_repo_root``, OR
    (b) its executable token matches an explicit verified target interpreter path, OR
    (c) its explicit working directory (if known) resolves to exact ``target_repo_root``.
    """
    target_norm = _normalize_scope_path(target_repo_root) if target_repo_root is not None else ""
    explicit_repos = list(_EXPLICIT_REPO_ARG_RE.finditer(cmdline))
    if explicit_repos:
        if not target_norm:
            return False
        for m in explicit_repos:
            raw_repo = m.group(1) or m.group(2) or m.group(3) or ""
            if not raw_repo or _normalize_scope_path(raw_repo) != target_norm:
                return False
        return True

    if proc_cwd and target_norm:
        if _normalize_scope_path(proc_cwd) == target_norm:
            return True

    exe_tok = _extract_exe_token(cmdline)
    if exe_tok and interpreter_paths:
        exe_norm = _normalize_scope_path(exe_tok)
        allowed_exes = {_normalize_scope_path(ip) for ip in interpreter_paths if ip}
        if exe_norm in allowed_exes:
            return True

    return False


def _list_stale_mcp_daemon_pids(
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    activated_utc: str = "",
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Return ``(stale_process_dicts, listing_error)`` normalized across Windows/POSIX."""
    from fractalpus.release_activation_gate import (
        _extract_process_fields,
        _is_mcp_serve_cmdline,
        _parse_iso_utc,
        _parse_process_start_utc,
    )

    lister = process_lister if process_lister is not None else _default_list_mcp_processes
    try:
        raw_procs = lister() or []
    except Exception as exc:
        return [], str(exc) or type(exc).__name__

    ownership_prefixes = _build_ownership_prefixes(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        site_packages_dirs=site_packages_dirs,
    )
    activated_dt = _parse_iso_utc(activated_utc) if activated_utc else None
    protected_pids = {os.getpid(), os.getppid()}
    candidates: list[dict[str, Any]] = []
    seen: set[int] = set()
    for proc in raw_procs:
        if not isinstance(proc, dict):
            continue
        pid, cmdline, raw_start = _extract_process_fields(proc)
        if pid is None or pid <= 0 or pid in protected_pids or pid in seen:
            continue
        cmdline_str = str(cmdline or "").strip()
        if not cmdline_str:
            continue
        if _SELF_QUERY_RE.search(cmdline_str):
            continue
        if not _is_mcp_serve_cmdline(cmdline_str):
            continue
        if ownership_prefixes or repo_root is not None or site_packages_dirs is not None:
            proc_cwd = str(proc.get("cwd") or proc.get("working_dir") or "").strip()
            interp_exes: list[str] = []
            if site_packages_dirs:
                for sp_raw in site_packages_dirs:
                    sp_p = Path(sp_raw)
                    for rel in ("python.exe", "Scripts/python.exe", "bin/python", "bin/python3"):
                        cand_exe = sp_p / rel
                        if cand_exe.name in ("python.exe", "python", "python3"):
                            interp_exes.append(str(cand_exe))
            if not _cmdline_matches_ownership(
                cmdline_str,
                ownership_prefixes,
                target_repo_root=repo_root,
                interpreter_paths=interp_exes,
                proc_cwd=proc_cwd,
            ):
                continue
        started_dt = _parse_process_start_utc(raw_start)
        if activated_dt is None or started_dt is None:
            # Require positive staleness evidence: both timestamps must be parseable.
            continue
        if started_dt >= activated_dt:
            # Daemon started at or after activation: healthy/fresh, do not recycle.
            continue
        seen.add(pid)
        candidates.append(
            {
                "pid": pid,
                "cmdline": cmdline_str,
                "started_utc": str(raw_start or ""),
            }
        )
    return candidates, None


def find_stale_mcp_daemon_pids(
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    activated_utc: str = "",
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """Return stale ``fractalpus mcp serve`` process dicts, excluding self and parent PID."""
    candidates, _err = _list_stale_mcp_daemon_pids(
        process_lister=process_lister,
        activated_utc=activated_utc,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        site_packages_dirs=site_packages_dirs,
    )
    return candidates


def recycle_mcp_pids(
    pids: list[int] | list[dict[str, Any]],
    *,
    dry_run: bool = False,
    process_killer: Callable[[int], bool] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Terminate exact numeric stale MCP PIDs (never kill-by-name)."""
    from fractalpus.release_activation_gate import (
        _extract_process_fields,
        _is_mcp_serve_cmdline,
    )

    protected_pids = {os.getpid(), os.getppid()}
    entries: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    for item in pids:
        if isinstance(item, dict):
            raw_pid = item.get("pid")
            expected_cmd = str(item.get("cmdline") or "").strip()
            expected_start = str(item.get("started_utc") or "").strip()
        else:
            raw_pid = item
            expected_cmd = ""
            expected_start = ""
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in protected_pids or pid in seen:
            continue
        seen.add(pid)
        entries.append((pid, expected_cmd, expected_start))

    numeric_pids = [pid for pid, _, _ in entries]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "candidate_pids": numeric_pids,
            "recycled_pids": [],
            "failed_pids": [],
        }

    # Always revalidate exact PID + command line + creation time immediately
    # before each termination so a PID reused mid-loop is never killed.
    lister = process_lister if process_lister is not None else _default_list_mcp_processes
    killer = process_killer if process_killer is not None else _default_kill_pid
    recycled: list[int] = []
    failed: list[int] = []
    skipped_changed: list[int] = []
    list_error = ""
    for pid, expected_cmd, expected_start in entries:
        live_by_pid: dict[int, tuple[str, str]] = {}
        try:
            for proc in lister() or []:
                if not isinstance(proc, dict):
                    continue
                lp_id, lp_cmd, lp_start = _extract_process_fields(proc)
                if lp_id is not None and lp_id > 0:
                    live_by_pid[lp_id] = (
                        str(lp_cmd or "").strip(),
                        str(lp_start or "").strip(),
                    )
        except Exception as exc:
            list_error = str(exc) or type(exc).__name__
            failed.append(pid)
            continue
        live_info = live_by_pid.get(pid)
        if live_info is None:
            skipped_changed.append(pid)
            continue
        current_cmd, current_start = live_info
        if not _is_mcp_serve_cmdline(current_cmd):
            skipped_changed.append(pid)
            continue
        if expected_cmd and current_cmd != expected_cmd:
            skipped_changed.append(pid)
            continue
        if expected_start and current_start != expected_start:
            skipped_changed.append(pid)
            continue
        try:
            ok = bool(killer(int(pid)))
        except Exception:
            ok = False
        if ok:
            recycled.append(pid)
        else:
            failed.append(pid)
    result: dict[str, Any] = {
        "ok": len(failed) == 0,
        "dry_run": False,
        "candidate_pids": numeric_pids,
        "recycled_pids": recycled,
        "failed_pids": failed,
        "skipped_changed_pids": skipped_changed,
    }
    if list_error:
        result["error"] = list_error
    return result


def _egg_referenced_in_easy_install_pth(sp_dir: Path, egg_entry: Path) -> bool:
    pth_file = sp_dir / "easy-install.pth"
    if not pth_file.is_file():
        return False
    try:
        egg_resolved = egg_entry.resolve()
    except OSError:
        return False
    try:
        for line in pth_file.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            cand_path = Path(stripped)
            try:
                cand_resolved = (
                    cand_path.resolve()
                    if cand_path.is_absolute()
                    else (sp_dir / stripped).resolve()
                )
            except OSError:
                continue
            if cand_resolved == egg_resolved:
                return True
    except OSError:
        return False
    return False


def _has_valid_surviving_dist_metadata(
    surviving_entries: list[Path],
    expected_version: str,
) -> bool:
    """Return True if a surviving ``*.dist-info`` has valid Name/Version METADATA."""
    exp_ver = str(expected_version or "").strip()
    for entry in surviving_entries:
        if entry.suffix.lower() != ".dist-info" or not entry.is_dir():
            continue
        meta = entry / "METADATA"
        if not meta.is_file():
            continue
        try:
            text = meta.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        has_name = False
        has_ver = False
        for line in text.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            vs = v.strip()
            if kl == "name" and vs.lower() == "fractalpus":
                has_name = True
            elif kl == "version" and (not exp_ver or vs == exp_ver):
                has_ver = True
            if has_name and has_ver:
                return True
    return False


def _declared_payload_version(init_file: Path) -> str:
    try:
        text = init_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"""(?m)^\s*__version__\s*=\s*["']([^"']+)["']""", text)
    return m.group(1).strip() if m else ""


def _verify_record_manifest_complete(sp_dir: Path, surviving_entries: list[Path]) -> bool:
    """Fail-closed check: if a surviving ``*.dist-info`` lists ``RECORD`` entries,
    every ``.py`` file under ``fractalpus/`` must exist and be readable/non-empty.
    """
    checked_any = False
    listed_py = 0
    for entry in surviving_entries:
        if entry.suffix.lower() != ".dist-info" or not entry.is_dir():
            continue
        record_file = entry / "RECORD"
        if not record_file.is_file():
            continue
        try:
            lines = record_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return False
        if not lines:
            return False
        checked_any = True
        for raw in lines:
            rel = raw.split(",", 1)[0].strip()
            if not rel:
                continue
            norm_rel = rel.replace("\\", "/")
            if norm_rel.startswith("fractalpus/") and norm_rel.endswith(".py"):
                listed_py += 1
                target = sp_dir / norm_rel
                try:
                    if not target.is_file() or target.stat().st_size == 0:
                        return False
                except OSError:
                    return False
    if checked_any and listed_py == 0:
        return False
    return checked_any or not any(e.suffix.lower() == ".dist-info" for e in surviving_entries)


def _has_surviving_importable_code(
    sp_dir: Path,
    surviving_entries: list[Path],
    expected_version: str = "",
) -> bool:
    """Return True if surviving importable ``fractalpus`` code exists in ``sp_dir``."""
    import zipfile

    exp_ver = str(expected_version or "").strip()
    pkg_init = sp_dir / "fractalpus" / "__init__.py"
    if pkg_init.is_file():
        # Require positive evidence of a complete target package payload, not just __init__.py.
        if not (sp_dir / "fractalpus" / "cli.py").is_file():
            return False
        if not _verify_record_manifest_complete(sp_dir, surviving_entries):
            return False
        declared = _declared_payload_version(pkg_init)
        if declared and exp_ver and declared != exp_ver:
            return False
        plugin_json = sp_dir / "fractalpus" / "_plugin_root" / "plugin.json"
        if plugin_json.is_file() and exp_ver:
            try:
                pdata = json.loads(plugin_json.read_text(encoding="utf-8"))
                pver = str(pdata.get("version") or "").strip() if isinstance(pdata, dict) else ""
                if pver and pver != exp_ver:
                    return False
            except (OSError, ValueError, TypeError):
                pass
        return True
    for entry in surviving_entries:
        try:
            if entry.is_symlink() or entry.suffix.lower() != ".egg":
                continue
            if not _egg_referenced_in_easy_install_pth(sp_dir, entry):
                continue
            if entry.is_dir():
                egg_init = entry / "fractalpus" / "__init__.py"
                if egg_init.is_file() and (entry / "fractalpus" / "cli.py").is_file():
                    declared = _declared_payload_version(egg_init)
                    if declared and exp_ver and declared != exp_ver:
                        continue
                    return True
            elif entry.is_file():
                try:
                    with zipfile.ZipFile(entry) as zf:
                        names = set(zf.namelist())
                        if "fractalpus/__init__.py" in names and "fractalpus/cli.py" in names:
                            return True
                except (zipfile.BadZipFile, OSError):
                    continue
        except OSError:
            continue
    return False


def _surviving_code_targets(sp_dir: Path) -> list[Path]:
    """Return resolved paths of surviving importable ``fractalpus`` code in ``sp_dir``."""
    targets: list[Path] = []
    seen: set[Path] = set()
    pkg_dir = sp_dir / "fractalpus"

    def _add(cand: Path) -> None:
        try:
            if cand.exists():
                resolved = cand.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    targets.append(resolved)
        except OSError:
            pass

    _add(pkg_dir / "__init__.py")
    _add(pkg_dir / "cli.py")
    _add(pkg_dir)
    if pkg_dir.is_dir():
        try:
            for root_dir, dirnames, filenames in os.walk(pkg_dir, topdown=True, followlinks=False):
                dirnames[:] = [
                    d for d in dirnames if d not in {"worktrees", ".worktrees", ".git", "__pycache__", "node_modules"}
                ]
                root_path = Path(root_dir)
                for dname in dirnames:
                    dpath = root_path / dname
                    if dpath.is_symlink():
                        _add(dpath)
                for fname in filenames:
                    fpath = root_path / fname
                    if fpath.is_symlink():
                        _add(fpath)
        except OSError:
            pass
    return targets


def _candidate_protects_surviving_code(candidate: Path, protected_targets: list[Path]) -> bool:
    """Return True if ``candidate`` resolves to, contains, or is inside any surviving code path."""
    if not protected_targets:
        return False
    try:
        cand_resolved = candidate.resolve()
    except OSError:
        return False
    for target in protected_targets:
        if (
            target == cand_resolved
            or cand_resolved in target.parents
            or target in cand_resolved.parents
        ):
            return True
    return False


def scan_site_packages_conflicts(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    authoritative_version: str = "",
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Scan site-packages dirs for conflicting fractalpus distributions and pip debris."""
    dirs = _discover_site_packages_dirs(site_packages_dirs, plugins_dir=plugins_dir)
    auth_ver = str(authoritative_version or "").strip()
    conflicts: list[dict[str, Any]] = []
    debris: list[dict[str, Any]] = []

    for sp_dir in dirs:
        if not sp_dir.is_dir():
            continue
        try:
            entries = sorted(sp_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        matched_dists: list[tuple[Path, str]] = []
        for entry in entries:
            name = entry.name
            if _PIP_DEBRIS_RE.match(name) and entry.is_dir() and not entry.is_symlink():
                debris.append(
                    {
                        "name": name,
                        "path": str(entry),
                        "site_packages": str(sp_dir),
                        "reason": "pip debris",
                    }
                )
                continue
            m = _DIST_EGG_RE.match(name)
            if m:
                matched_dists.append((entry, m.group("ver")))

        if not matched_dists:
            continue

        protected_targets = _surviving_code_targets(sp_dir)

        if auth_ver:
            surviving_entries = [entry for entry, ver in matched_dists if ver == auth_ver]
            # NEVER delete the sole installed Fractalpus distribution or any dist
            # unless surviving importable target-version code exists in this site-packages.
            if not surviving_entries or len(matched_dists) <= 1:
                continue
            if not _has_surviving_importable_code(sp_dir, surviving_entries, auth_ver):
                continue
            if not _has_valid_surviving_dist_metadata(surviving_entries, auth_ver):
                continue
            for entry, ver in matched_dists:
                if ver != auth_ver:
                    if _candidate_protects_surviving_code(entry, protected_targets):
                        continue
                    conflicts.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "site_packages": str(sp_dir),
                            "version": ver,
                            "authoritative_version": auth_ver,
                            "reason": "version mismatch against authoritative version",
                        }
                    )
        elif len(matched_dists) > 1:
            # Keep the highest PEP 440 version distribution; flag all others as stale.
            highest_ver = max(
                (ver for _, ver in matched_dists),
                key=_parse_version_key,
            )
            surviving_entries = [entry for entry, ver in matched_dists if ver == highest_ver]
            if not _has_surviving_importable_code(sp_dir, surviving_entries, highest_ver):
                continue
            if not _has_valid_surviving_dist_metadata(surviving_entries, highest_ver):
                continue
            for entry, ver in matched_dists:
                if ver != highest_ver:
                    if _candidate_protects_surviving_code(entry, protected_targets):
                        continue
                    conflicts.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "site_packages": str(sp_dir),
                            "version": ver,
                            "authoritative_version": highest_ver,
                            "reason": "stale duplicate distribution",
                        }
                    )

    return {
        "site_packages_dirs": [str(d) for d in dirs],
        "authoritative_version": auth_ver,
        "conflicts": conflicts,
        "debris": debris,
    }


def reconcile_ops_lockfile(
    repo_root: Path | str,
    *,
    dry_run: bool = False,
    plugins_dir: Path | str | None = None,
    installed_version: str | None = None,
) -> dict[str, Any]:
    """Compare and reconcile ``.ops/fractalpus.lock.json`` against verified Fractalpus provenance."""
    root = Path(repo_root)
    lock_path = root / ".ops" / "fractalpus.lock.json"
    @contextlib.contextmanager
    def _sibling_lock(path: Path) -> Iterator[None]:
        if dry_run:
            yield
            return
        sibling = path if path.name.lower().endswith(".lock") else path.with_name(path.name + ".lock")
        sibling.parent.mkdir(parents=True, exist_ok=True)
        fh = open(sibling, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            fh.close()

    with _sibling_lock(lock_path):
        return _reconcile_ops_lockfile_unlocked(
            root=root,
            lock_path=lock_path,
            dry_run=dry_run,
            plugins_dir=plugins_dir,
            installed_version=installed_version,
        )


def _reconcile_ops_lockfile_unlocked(
    *,
    root: Path,
    lock_path: Path,
    dry_run: bool,
    plugins_dir: Path | str | None,
    installed_version: str | None = None,
) -> dict[str, Any]:
    if not lock_path.is_file():
        return {
            "ok": True,
            "present": False,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
        }

    try:
        original_lock_bytes = lock_path.read_bytes()
        data = json.loads(original_lock_bytes.decode("utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
            "error": str(exc) or type(exc).__name__,
        }

    if not isinstance(data, dict):
        return {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
            "error": "lockfile root must be a JSON object",
        }

    is_self_repo = _is_fractalpus_pyproject(root)
    receipt: dict[str, Any] | None = None
    repo_scoped_receipt = False
    if not is_self_repo:
        # Check for an explicit repo-scoped receipt first; never trust an unrelated
        # shared plugin receipt to overwrite a downstream repo's pinned provenance.
        try:
            from fractalpus.upgrade_cells.activation_receipt import REPO_RECEIPT_REL_PATH

            repo_receipt_file = root / REPO_RECEIPT_REL_PATH
            if repo_receipt_file.is_file():
                parsed_repo_receipt = json.loads(repo_receipt_file.read_text(encoding="utf-8"))
                if isinstance(parsed_repo_receipt, dict):
                    receipt = parsed_repo_receipt
                    repo_scoped_receipt = True
        except Exception:
            receipt = None
        if receipt is None:
            try:
                shared = read_activation_receipt(
                    repo_root=root,
                    plugins_dir=Path(plugins_dir) if plugins_dir is not None else None,
                )
                if isinstance(shared, dict):
                    shared_repo = str(shared.get("repo_root") or "").strip()
                    if shared_repo and _normalize_scope_path(shared_repo) == _normalize_scope_path(root):
                        receipt = shared
                        repo_scoped_receipt = True
            except Exception:
                receipt = None
    else:
        try:
            receipt = read_activation_receipt(
                repo_root=root,
                plugins_dir=Path(plugins_dir) if plugins_dir is not None else None,
            )
        except Exception:
            receipt = None

    receipt_version_mismatch = False
    if is_self_repo:
        auth_version = _read_authoritative_version(root)
        receipt_ver = (
            str(receipt.get("activated_version") or "").strip()
            if isinstance(receipt, dict)
            else ""
        )
        if isinstance(receipt, dict) and receipt_ver and auth_version and receipt_ver != auth_version:
            head_sha = ""
            receipt_version_mismatch = True
        else:
            head_sha = (
                str(receipt.get("activated_commit_sha") or "").strip()
                if isinstance(receipt, dict)
                else ""
            )
    elif repo_scoped_receipt and isinstance(receipt, dict) and receipt.get("activated_version"):
        auth_version = str(receipt.get("activated_version") or "").strip()
        head_sha = str(receipt.get("activated_commit_sha") or "").strip()
    elif installed_version and str(installed_version).strip().lstrip("vV"):
        auth_version = str(installed_version).strip().lstrip("vV")
        head_sha = ""
    else:
        return {
            "ok": True,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "skipped_unverified_repo": True,
            "dry_run": bool(dry_run),
            "changes": {},
        }

    changes: dict[str, dict[str, Any]] = {}
    new_data = dict(data)
    issue = ""

    if auth_version:
        has_nonempty_version_key = any(
            key in new_data and str(new_data.get(key) or "").strip()
            for key in LOCKFILE_VERSION_KEYS
        )
        if not has_nonempty_version_key:
            issue = "missing_version"
            changes["installed_version"] = {
                "old": new_data.get("installed_version"),
                "new": auth_version,
            }
            new_data["installed_version"] = auth_version
        else:
            for key in LOCKFILE_VERSION_KEYS:
                if key in new_data and str(new_data.get(key) or "").strip() != auth_version:
                    changes[key] = {"old": new_data.get(key), "new": auth_version}
                    new_data[key] = auth_version
    if head_sha:
        if "commit_sha" in new_data and str(new_data.get("commit_sha") or "").strip() != head_sha:
            changes["commit_sha"] = {"old": new_data.get("commit_sha"), "new": head_sha}
            new_data["commit_sha"] = head_sha

    drifted = bool(changes)
    if not drifted or dry_run:
        res: dict[str, Any] = {
            "ok": True,
            "present": True,
            "path": str(lock_path),
            "drifted": drifted,
            "updated": False,
            "dry_run": bool(dry_run),
            "authoritative_version": auth_version,
            "head_sha": head_sha,
            "changes": changes,
        }
        if issue:
            res["issue"] = issue
        if receipt_version_mismatch:
            res["receipt_version_mismatch"] = True
        return res

    stamp = _utc_now_iso()
    new_data["updated_utc"] = stamp
    new_data["updated_at"] = stamp
    reconciled_bytes = (json.dumps(new_data, indent=2) + "\n").encode("utf-8")
    try:
        _write_bytes_atomic(
            lock_path,
            reconciled_bytes,
            expected_bytes=original_lock_bytes,
        )
    except (OSError, RuntimeError) as exc:
        err_res: dict[str, Any] = {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": True,
            "updated": False,
            "dry_run": False,
            "authoritative_version": auth_version,
            "head_sha": head_sha,
            "changes": changes,
            "error": str(exc) or type(exc).__name__,
        }
        if issue:
            err_res["issue"] = issue
        return err_res
    ok_res: dict[str, Any] = {
        "ok": True,
        "present": True,
        "path": str(lock_path),
        "drifted": True,
        "updated": True,
        "dry_run": False,
        "authoritative_version": auth_version,
        "head_sha": head_sha,
        "changes": changes,
    }
    if issue:
        ok_res["issue"] = issue
    return ok_res


def _rewrite_bare_python_command(cmd: str, python_exe: str) -> tuple[str, bool]:
    m = _BARE_PYTHON_CMD_RE.match(cmd)
    if not m:
        return cmd, False
    quoted_exe = f'"{python_exe}"'
    return f"{m.group('lead')}{quoted_exe}{m.group('tail')}", True


def _walk_and_repair_hooks_obj(
    obj: Any,
    python_exe: str,
    repairs: list[dict[str, str]],
) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "command" and isinstance(v, str):
                new_cmd, changed = _rewrite_bare_python_command(v, python_exe)
                if changed:
                    repairs.append({"old": v, "new": new_cmd})
                out[k] = new_cmd
            else:
                out[k] = _walk_and_repair_hooks_obj(v, python_exe, repairs)
        return out
    if isinstance(obj, list):
        return [_walk_and_repair_hooks_obj(item, python_exe, repairs) for item in obj]
    return obj


def repair_hooks_json(
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Repair bare ``python``/``python3`` commands in ``plugins_dir/fractalpus/hooks.json``."""
    plugin_root = Path(plugins_dir) / "fractalpus"
    hooks_path = plugin_root / "hooks.json"
    if not hooks_path.is_file():
        return {
            "ok": True,
            "present": False,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
        }

    if is_link(plugin_root):
        return {
            "ok": True,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "skipped_linked_install": True,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
        }

    try:
        original_bytes = hooks_path.read_bytes()
        data = json.loads(original_bytes.decode("utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }

    repairs: list[dict[str, str]] = []
    new_data = _walk_and_repair_hooks_obj(data, sys.executable, repairs)
    needs_repair = bool(repairs)

    if dry_run or not needs_repair:
        return {
            "ok": True,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": needs_repair,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": repairs,
            "canary": None,
        }

    repaired_bytes = (json.dumps(new_data, indent=2) + "\n").encode("utf-8")
    try:
        pre_write_bytes = hooks_path.read_bytes()
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }
    if pre_write_bytes != original_bytes:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": "concurrent_modification_before_write",
        }
    try:
        _write_bytes_atomic(
            hooks_path,
            repaired_bytes,
            expected_bytes=original_bytes,
        )
    except (OSError, RuntimeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }

    canary_result: dict[str, Any]
    if hook_canary_runner is not None:
        try:
            canary_result = hook_canary_runner(hooks_path.parent)
            if not isinstance(canary_result, dict):
                canary_result = {"ok": False, "error": "canary_returned_non_dict"}
        except Exception as exc:
            canary_result = {"ok": False, "error": str(exc) or type(exc).__name__}
    else:
        try:
            from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

            canary_result = run_stripped_path_hook_canary(
                hooks_path.parent,
                hooks_json_path=hooks_path,
            )
            if not isinstance(canary_result, dict):
                canary_result = {"ok": False, "error": "canary_returned_non_dict"}
        except Exception as exc:
            canary_result = {"ok": False, "error": str(exc) or type(exc).__name__}

    canary_ok = bool(canary_result.get("ok", False))
    restored = False
    rollback_skipped = False
    if not canary_ok:
        try:
            _write_bytes_atomic(
                hooks_path,
                original_bytes,
                expected_bytes=repaired_bytes,
            )
            restored = True
        except RuntimeError:
            restored = False
            rollback_skipped = True
        except OSError:
            restored = False

    out: dict[str, Any] = {
        "ok": canary_ok,
        "present": True,
        "path": str(hooks_path),
        "needs_repair": True,
        "repaired": canary_ok,
        "restored": restored,
        "dry_run": False,
        "repairs": repairs,
        "canary": canary_result,
    }
    if rollback_skipped:
        out["rollback_skipped_concurrent_modification"] = True
    return out


@contextlib.contextmanager
def _healer_upgrade_lock() -> Iterator[tuple[bool, Path, str | None]]:
    """Acquire exclusive lockfile(s) aligned with ``scripts/upgrade_lock.py``."""
    try:
        from scripts.upgrade_lock import default_upgrade_lock_path

        default_lock_path = Path(default_upgrade_lock_path())
    except Exception:
        default_lock_path = Path(tempfile.gettempdir()) / DEFAULT_UPGRADE_LOCK_NAME

    lock_paths: list[Path] = [default_lock_path]
    env_override = os.environ.get("FRACTALPUS_UPGRADE_LOCK")
    if env_override:
        override_path = Path(env_override)
        if os.path.normcase(os.path.normpath(str(override_path))) != os.path.normcase(
            os.path.normpath(str(default_lock_path))
        ):
            lock_paths.append(override_path)

    # Acquire in deterministic sorted order to prevent deadlocks.
    import uuid

    lock_paths.sort(key=lambda p: os.path.normcase(os.path.normpath(str(p))))
    acquired: list[tuple[Path, str]] = []

    def _release_if_owned(lp: Path, token: str) -> None:
        try:
            raw = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if isinstance(raw, dict) and raw.get("token") == token:
            try:
                lp.unlink(missing_ok=True)
            except OSError:
                pass

    for lp in lock_paths:
        fd: int | None = None
        token = uuid.uuid4().hex
        meta = json.dumps(
            {"pid": os.getpid(), "token": token, "started_at": time.time()}
        ).encode("utf-8")
        try:
            lp.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, meta)
            os.close(fd)
            fd = None
            acquired.append((lp, token))
        except FileExistsError:
            for prev_lp, prev_tok in reversed(acquired):
                _release_if_owned(prev_lp, prev_tok)
            yield False, lp, f"upgrade_lock_busy:{lp}"
            return
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            for prev_lp, prev_tok in reversed(acquired):
                _release_if_owned(prev_lp, prev_tok)
            yield False, lp, str(exc) or type(exc).__name__
            return

    try:
        yield True, lock_paths[0], None
    finally:
        for lp, tok in reversed(acquired):
            _release_if_owned(lp, tok)


def _extract_shebang_interpreter(bin_path: Path) -> str | None:
    """Return the interpreter path from a script's ``#!`` shebang line, if present."""
    try:
        with bin_path.open("rb") as handle:
            first_line = handle.readline(4096)
    except OSError:
        return None
    if not first_line.startswith(b"#!"):
        return None
    text = first_line[2:].decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if text[0] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        return text[1:end].strip() if end != -1 else text[1:].strip()
    return text.split(None, 1)[0].strip()


def _is_valid_dist_info(dist_dir: Path) -> tuple[bool, str]:
    """Return ``(is_valid, reason)`` for a ``fractalpus-*.dist-info`` directory."""
    meta = dist_dir / "METADATA"
    if not meta.is_file():
        return False, "missing_metadata"
    try:
        text = meta.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"unreadable_metadata:{exc}"
    has_name = False
    has_version = False
    for line in text.splitlines():
        if not line.strip():
            break
        lower = line.lower()
        if lower.startswith("name:") and line.split(":", 1)[1].strip():
            has_name = True
        elif lower.startswith("version:") and line.split(":", 1)[1].strip():
            has_version = True
    if not has_name or not has_version:
        return False, "missing_name_or_version"
    return True, ""


def detect_dirty_install_states(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    bin_dirs: list[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Detect broken wheels, editable shadows, and stale console-script binaries."""
    effective_sp = _discover_site_packages_dirs(site_packages_dirs, plugins_dir=plugins_dir)
    broken_wheels: list[dict[str, Any]] = []
    editable_shadows: list[dict[str, Any]] = []
    stale_binaries: list[dict[str, Any]] = []
    issues: list[str] = []

    for sp_dir in effective_sp:
        if not sp_dir.is_dir():
            continue
        try:
            entries = sorted(sp_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        valid_wheels: list[Path] = []
        editable_candidates: list[Path] = []

        for entry in entries:
            name_lower = entry.name.lower()
            if (
                name_lower.startswith("fractalpus-")
                and name_lower.endswith(".dist-info")
                and entry.is_dir()
            ):
                is_valid, reason = _is_valid_dist_info(entry)
                if is_valid:
                    valid_wheels.append(entry)
                else:
                    broken_wheels.append(
                        {"path": str(entry), "kind": "dist-info", "reason": reason}
                    )
                    issues.append(f"broken_wheel:{entry}:{reason}")
                continue

            is_pth = "fractalpus" in name_lower and name_lower.endswith(".pth")
            is_egg_link = name_lower == "fractalpus.egg-link"
            if (is_pth or is_egg_link) and entry.is_file():
                is_editable = name_lower.startswith("__editable__.fractalpus") or is_egg_link
                if is_editable:
                    editable_candidates.append(entry)
                try:
                    lines = [
                        ln.strip()
                        for ln in entry.read_text(encoding="utf-8", errors="replace").splitlines()
                        if ln.strip() and not ln.strip().startswith("#")
                    ]
                except OSError as exc:
                    broken_wheels.append(
                        {
                            "path": str(entry),
                            "kind": "egg-link" if is_egg_link else "pth",
                            "reason": f"unreadable:{exc}",
                        }
                    )
                    issues.append(f"broken_wheel:{entry}:unreadable:{exc}")
                    continue
                target_lines = [ln for ln in lines if not ln.startswith("import ")]
                if target_lines:
                    missing_targets: list[str] = []
                    for tgt in target_lines:
                        tgt_path = Path(tgt)
                        resolved_tgt = tgt_path if tgt_path.is_absolute() else (sp_dir / tgt)
                        if not resolved_tgt.exists():
                            missing_targets.append(tgt)
                    if missing_targets:
                        broken_wheels.append(
                            {
                                "path": str(entry),
                                "kind": "egg-link" if is_egg_link else "pth",
                                "reason": "missing_target",
                                "missing_targets": missing_targets,
                            }
                        )
                        issues.append(f"broken_wheel:{entry}:missing_target")

        if valid_wheels and editable_candidates:
            wheel_paths = [str(w) for w in valid_wheels]
            for cand in editable_candidates:
                editable_shadows.append(
                    {
                        "path": str(cand),
                        "kind": "egg-link" if cand.name.lower().endswith(".egg-link") else "pth",
                        "coexists_with": wheel_paths,
                    }
                )
                issues.append(f"editable_shadow:{cand}")

    norm_expected_py = _normalize_scope_path(python_executable) if python_executable else ""
    for raw_bin in (bin_dirs or []):
        bin_dir = Path(raw_bin)
        if not bin_dir.is_dir():
            continue
        for fname in ("fractalpus", "fractalpus.exe", "fractalpus-script.py"):
            cand = bin_dir / fname
            if not cand.is_file():
                continue
            shebang = _extract_shebang_interpreter(cand)
            if not shebang:
                continue
            shebang_path = Path(shebang)
            if not shebang_path.exists():
                stale_binaries.append(
                    {
                        "path": str(cand),
                        "shebang": shebang,
                        "reason": "missing_interpreter",
                    }
                )
                issues.append(f"stale_binary:{cand}:missing_interpreter")
            elif norm_expected_py and _normalize_scope_path(shebang) != norm_expected_py:
                stale_binaries.append(
                    {
                        "path": str(cand),
                        "shebang": shebang,
                        "expected_python": python_executable,
                        "reason": "interpreter_mismatch",
                    }
                )
                issues.append(f"stale_binary:{cand}:interpreter_mismatch")

    return {
        "ok": not broken_wheels and not editable_shadows and not stale_binaries,
        "broken_wheels": broken_wheels,
        "editable_shadows": editable_shadows,
        "stale_binaries": stale_binaries,
        "issues": issues,
    }


def heal_dirty_install(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    dry_run: bool = False,
    site_packages_dirs: list[Path | str] | None = None,
    bin_dirs: list[Path | str] | None = None,
    receipt_path: Path | str | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    run_doctor_check: bool = True,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    auto_recycle_mcp_on_lock: bool = True,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run all self-healing steps for a dirty Fractalpus install."""
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root else Path.cwd().resolve()
    resolved_plugins = (
        Path(plugins_dir).expanduser().resolve()
        if plugins_dir
        else (resolved_home / ".gemini" / "config" / "plugins")
    )
    errors: list[str] = []

    # 1. MCP stale PID detection (before site-packages removal so lock callback can recycle)
    receipt_for_mcp: dict[str, Any] | None = None
    try:
        receipt_for_mcp = read_activation_receipt(
            repo_root=resolved_repo,
            plugins_dir=resolved_plugins,
        )
    except Exception:
        receipt_for_mcp = None
    activated_utc = (
        str(receipt_for_mcp.get("activated_utc") or "").strip()
        if isinstance(receipt_for_mcp, dict)
        else ""
    )

    discovered_sp_dirs = _discover_site_packages_dirs(
        site_packages_dirs,
        plugins_dir=resolved_plugins,
        home_dir=resolved_home if home_dir is not None else None,
        repo_root=resolved_repo,
    )
    stale_mcp_entries, mcp_list_error = _list_stale_mcp_daemon_pids(
        process_lister=process_lister,
        activated_utc=activated_utc,
        repo_root=resolved_repo,
        plugins_dir=resolved_plugins,
        site_packages_dirs=discovered_sp_dirs,
    )
    candidate_pids = [entry["pid"] for entry in stale_mcp_entries]
    mcp_result: dict[str, Any] = {
        "ok": mcp_list_error is None,
        "dry_run": bool(dry_run),
        "candidate_pids": candidate_pids,
        "recycled_pids": [],
        "failed_pids": [],
    }
    if mcp_list_error is not None:
        mcp_result["error"] = mcp_list_error
        errors.append(f"mcp_list_failed:{mcp_list_error}")
    recycled_for_lock = False

    def _recycle_once(_exc: BaseException) -> None:
        nonlocal recycled_for_lock, mcp_result
        if dry_run or not auto_recycle_mcp_on_lock or recycled_for_lock or not stale_mcp_entries:
            return
        recycled_for_lock = True
        mcp_result = recycle_mcp_pids(
            stale_mcp_entries,
            dry_run=False,
            process_killer=process_killer,
            process_lister=process_lister,
        )

    lock_cm: contextlib.AbstractContextManager[tuple[bool, Path | None, str | None]]
    if dry_run:
        lock_cm = contextlib.nullcontext((True, None, None))
    else:
        lock_cm = _healer_upgrade_lock()

    with lock_cm as (lock_acquired, _lock_path, lock_error):
        if not lock_acquired:
            err_msg = lock_error or "upgrade_lock_busy"
            errors.append(err_msg)
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "repo_root": str(resolved_repo),
                "plugins_dir": str(resolved_plugins),
                "errors": errors,
                "dirty_states": {
                    "before": {
                        "ok": False,
                        "broken_wheels": [],
                        "editable_shadows": [],
                        "stale_binaries": [],
                        "issues": [],
                    },
                    "after": {
                        "ok": False,
                        "broken_wheels": [],
                        "editable_shadows": [],
                        "stale_binaries": [],
                        "issues": [],
                    },
                    "repaired": [],
                },
                "split_brain": {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "pythons": [],
                    "site_packages_dirs": [],
                    "authoritative_version": "",
                    "conflicts": [],
                    "debris": [],
                    "removed": [],
                    "skipped_missing": [],
                    "failures": [],
                },
                "mcp_processes": mcp_result,
                "lockfile": {"ok": True, "present": False, "drifted": False, "updated": False},
                "hooks": {"ok": True, "present": False, "needs_repair": False, "repaired": False},
                "shadow_eviction": {
                    "ok": True,
                    "degraded": False,
                    "dry_run": bool(dry_run),
                    "evicted": [],
                    "planned": [],
                    "skipped_missing": [],
                    "deferred": [],
                },
                "stale_egg_info": {
                    "ok": True,
                    "degraded": False,
                    "dry_run": bool(dry_run),
                    "repo_root": str(resolved_repo),
                    "planned": [],
                    "evicted": [],
                    "skipped_tracked": [],
                    "skipped_symlinks": [],
                    "skipped_outside": [],
                    "skipped_unverified": [],
                    "skipped_missing": [],
                    "failed": [],
                },
                "hollow_namespaces": {
                    "ok": True,
                    "healed": False,
                    "dry_run": bool(dry_run),
                    "probed": [],
                    "hollow_detected": [],
                    "quarantined": [],
                    "skipped_real": [],
                    "errors": [],
                },
                "doctor": None,
            }

        # 2. Split-brain multi-Python & site-packages conflict/debris scan + repair
        def _ok_interpreter_exes(probe: Any) -> set[str]:
            ok_set: set[str] = set()
            if isinstance(probe, dict):
                for exe_key, entry in probe.items():
                    if not isinstance(entry, dict) or not entry.get("ok"):
                        continue
                    exe = str(entry.get("python") or entry.get("executable") or exe_key or "").strip()
                    if exe:
                        ok_set.add(exe)
            elif isinstance(probe, list):
                for entry in probe:
                    if not isinstance(entry, dict) or not entry.get("ok"):
                        continue
                    exe = str(entry.get("python") or entry.get("executable") or "").strip()
                    if exe:
                        ok_set.add(exe)
            return ok_set

        pythons_probe = probe_all_local_pythons(repo_root=resolved_repo, prober=python_prober)
        baseline_ok_exes = _ok_interpreter_exes(pythons_probe)
        auth_version = _read_authoritative_version(resolved_repo)
        effective_sp_dirs = _discover_site_packages_dirs(
            site_packages_dirs,
            plugins_dir=resolved_plugins,
            home_dir=resolved_home if home_dir is not None else None,
            repo_root=resolved_repo,
        )
        dirty_states_before = detect_dirty_install_states(
            site_packages_dirs=effective_sp_dirs,
            bin_dirs=bin_dirs,
            plugins_dir=resolved_plugins,
        )
        repaired_dirty_states: list[dict[str, Any]] = []
        if not dry_run:
            dirty_targets = (
                list(dirty_states_before["broken_wheels"])
                + list(dirty_states_before["editable_shadows"])
                + list(dirty_states_before["stale_binaries"])
            )
            for item in dirty_targets:
                res = remove_path_resilient(
                    item["path"],
                    max_retries=max_retries,
                    retry_delay_s=retry_delay_s,
                    remove_fn=remove_fn,
                )
                repaired_dirty_states.append(res)
                if not res.get("ok"):
                    errors.append(
                        f"dirty_state_remove_failed:{item['path']}:{res.get('error', '')}"
                    )
            dirty_states_after = detect_dirty_install_states(
                site_packages_dirs=effective_sp_dirs,
                bin_dirs=bin_dirs,
                plugins_dir=resolved_plugins,
            )
        else:
            dirty_states_after = dirty_states_before
        sp_scan = scan_site_packages_conflicts(
            site_packages_dirs=effective_sp_dirs,
            authoritative_version=auth_version,
            plugins_dir=resolved_plugins,
        )
        removed: list[dict[str, Any]] = []
        skipped_missing: list[dict[str, Any]] = []
        remove_failures: list[dict[str, Any]] = []

        if not dry_run:
            targets = list(sp_scan["conflicts"]) + list(sp_scan["debris"])
            for item in targets:
                res = remove_path_resilient(
                    item["path"],
                    max_retries=max_retries,
                    retry_delay_s=retry_delay_s,
                    remove_fn=remove_fn,
                    on_lock_callback=_recycle_once if auto_recycle_mcp_on_lock else None,
                )
                if res.get("already_missing"):
                    skipped_missing.append(res)
                elif res.get("removed"):
                    removed.append(res)
                elif not res.get("ok"):
                    remove_failures.append(res)
                    errors.append(
                        f"site_packages_remove_failed:{item['path']}:{res.get('error', '')}"
                    )

        regressed_exes: list[str] = []
        if not dry_run and removed:
            pythons_probe = probe_all_local_pythons(repo_root=resolved_repo, prober=python_prober)
            post_ok_exes = _ok_interpreter_exes(pythons_probe)
            regressed_exes = sorted(baseline_ok_exes - post_ok_exes)
            for reg_exe in regressed_exes:
                errors.append(f"interpreter_regressed:{reg_exe}")

        interpreter_versions: dict[str, str] = {}
        if isinstance(pythons_probe, dict):
            for exe_key, entry in pythons_probe.items():
                if not isinstance(entry, dict):
                    continue
                exe = str(entry.get("python") or entry.get("executable") or exe_key or "").strip()
                ver = str(entry.get("version") or "").strip()
                if exe and ver:
                    interpreter_versions[exe] = ver
        elif isinstance(pythons_probe, list):
            for entry in pythons_probe:
                if not isinstance(entry, dict):
                    continue
                exe = str(entry.get("python") or entry.get("executable") or "").strip()
                ver = str(entry.get("version") or "").strip()
                if exe and ver:
                    interpreter_versions[exe] = ver
        distinct_versions = sorted(set(interpreter_versions.values()))
        version_mismatch = len(distinct_versions) > 1
        if version_mismatch:
            errors.append(f"python_version_mismatch:{','.join(distinct_versions)}")

        split_brain_result: dict[str, Any] = {
            "ok": len(remove_failures) == 0 and not version_mismatch and not regressed_exes,
            "dry_run": bool(dry_run),
            "pythons": pythons_probe,
            "interpreter_versions": interpreter_versions,
            "version_mismatch": version_mismatch,
            "regressed_interpreters": regressed_exes,
            "site_packages_dirs": sp_scan["site_packages_dirs"],
            "authoritative_version": auth_version,
            "conflicts": sp_scan["conflicts"],
            "debris": sp_scan["debris"],
            "removed": removed,
            "skipped_missing": skipped_missing,
            "failures": remove_failures,
        }

        # If not dry_run and we still have stale MCP PIDs that weren't recycled during a lock event,
        # recycle them now.
        if not dry_run and stale_mcp_entries and not recycled_for_lock:
            mcp_result = recycle_mcp_pids(
                stale_mcp_entries,
                dry_run=False,
                process_killer=process_killer,
                process_lister=process_lister,
            )
        if not mcp_result.get("ok", True) and mcp_list_error is None:
            errors.append(f"mcp_recycle_failed:{mcp_result.get('failed_pids')}")

        # 3. Reconcile .ops/fractalpus.lock.json
        lockfile_result = reconcile_ops_lockfile(
            resolved_repo,
            dry_run=dry_run,
            plugins_dir=resolved_plugins,
        )
        if not lockfile_result.get("ok", True):
            errors.append(f"lockfile_reconcile_failed:{lockfile_result.get('error', '')}")

        # 4. Repair hooks.json bare python/python3 commands
        hooks_result = repair_hooks_json(
            resolved_plugins,
            dry_run=dry_run,
            hook_canary_runner=hook_canary_runner,
        )
        if not hooks_result.get("ok", True):
            errors.append(f"hooks_repair_failed:{hooks_result.get('error', '')}")

        # 5. Resilient shadow plugin eviction
        shadow_result = evict_shadow_plugin_dirs_resilient(
            resolved_plugins,
            dry_run=dry_run,
            max_attempts=max_retries,
            retry_delay_s=retry_delay_s,
            move_fn=move_fn,
        )
        if not shadow_result.get("ok", True):
            errors.append(f"shadow_eviction_failed:{shadow_result.get('error', '')}")

        # 5b. Stale untracked *.egg-info directory eviction (UD-3)
        egg_info_result = evict_stale_untracked_egg_info_dirs(
            resolved_repo,
            dry_run=dry_run,
            max_retries=max_retries,
            retry_delay_s=retry_delay_s,
            remove_fn=remove_fn,
        )
        if not egg_info_result.get("ok", True):
            errors.append(f"stale_egg_info_eviction_failed:{len(egg_info_result.get('failed', []))}")

        # 5c. Hollow PEP-420 namespace detection & safe quarantine (#8499)
        hollow_ns_result = heal_hollow_namespaces(
            site_packages_dirs=effective_sp_dirs if site_packages_dirs is not None else None,
            plugins_dir=resolved_plugins,
            dry_run=dry_run,
            move_fn=move_fn,
        )
        if not hollow_ns_result.get("ok", True):
            errors.append(
                f"hollow_namespace_heal_failed:{len(hollow_ns_result.get('errors', []))}"
            )

    # 6. Post-heal doctor verification (skipped in dry-run to avoid running executable hooks).
    doctor_summary: dict[str, Any] | None = None
    if run_doctor_check:
        if dry_run:
            doctor_summary = {
                "ok": True,
                "status": "skipped",
                "skipped": "dry_run_skip_executable_hooks",
                "exit_code": 0,
                "summary": {},
                "counts": None,
                "checks_count": 0,
            }
        else:
            try:
                from fractalpus.doctor import run_doctor

                doc = run_doctor(
                    repo_root=resolved_repo,
                    plugins_dir=resolved_plugins,
                    fix=False,
                )
                checks = doc.get("checks") if isinstance(doc, dict) else []
                doctor_summary = {
                    "ok": bool(doc.get("ok", False)) if isinstance(doc, dict) else False,
                    "status": str(doc.get("status", "")) if isinstance(doc, dict) else "",
                    "exit_code": doc.get("exit_code") if isinstance(doc, dict) else None,
                    "summary": doc.get("summary") if isinstance(doc, dict) else None,
                    "counts": doc.get("counts") if isinstance(doc, dict) else None,
                    "checks_count": len(checks) if isinstance(checks, list) else 0,
                }
            except Exception as exc:
                doctor_summary = {
                    "ok": False,
                    "status": "error",
                    "exit_code": 1,
                    "summary": str(exc) or type(exc).__name__,
                    "counts": None,
                    "checks_count": 0,
                }
                errors.append(f"doctor_check_failed:{doctor_summary['summary']}")

    ok = (
        len(errors) == 0
        and split_brain_result["ok"]
        and mcp_result["ok"]
        and lockfile_result["ok"]
        and hooks_result["ok"]
        and shadow_result["ok"]
        and egg_info_result["ok"]
        and hollow_ns_result["ok"]
        and (True if doctor_summary is None else doctor_summary["ok"])
    )

    result: dict[str, Any] = {
        "ok": bool(ok),
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "errors": errors,
        "dirty_states": {
            "before": dirty_states_before,
            "after": dirty_states_after,
            "repaired": repaired_dirty_states,
        },
        "split_brain": split_brain_result,
        "mcp_processes": mcp_result,
        "lockfile": lockfile_result,
        "hooks": hooks_result,
        "shadow_eviction": shadow_result,
        "stale_egg_info": egg_info_result,
        "hollow_namespaces": hollow_ns_result,
        "doctor": doctor_summary,
    }
    if receipt_path is not None:
        from fractalpus.upgrade_cells.canary_rollback import write_upgrade_receipt

        receipt = write_upgrade_receipt(
            receipt_path,
            {
                "event": "dirty_install_heal",
                "timestamp_utc": _utc_now_iso(),
                "ok": bool(ok),
                "dry_run": bool(dry_run),
                "repo_root": str(resolved_repo),
                "plugins_dir": str(resolved_plugins),
                "errors": list(errors),
                "dirty_states_before_ok": bool(dirty_states_before["ok"]),
                "dirty_states_after_ok": bool(dirty_states_after["ok"]),
            },
        )
        result["receipt"] = receipt
    return result


def sweep_stale_tilde_temp_dirs(
    plugin_root: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    remove_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Detect and sweep stale ``~*`` temp directories under plugin root and ``skills/``.

    Uses bounded retry via :func:`remove_path_resilient` on transient lock errors
    (e.g. Windows ``WinError 5/32/33``). Never removes non-tilde live directories,
    files, or symlinks.
    """
    root = Path(plugin_root)
    scan_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for cand in (root, root / "skills"):
        key = os.path.normcase(str(cand))
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        if cand.is_dir() and not is_link(cand):
            scan_dirs.append(cand)

    targets: list[Path] = []
    for base in scan_dirs:
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.startswith("~"):
                continue
            try:
                if entry.is_dir() and not is_link(entry):
                    targets.append(entry)
            except OSError:
                continue

    removed: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    if not dry_run:
        for target in targets:
            res = remove_path_resilient(
                target,
                max_retries=max_retries,
                retry_delay_s=retry_delay_s,
                remove_fn=remove_fn,
            )
            if res.get("already_missing"):
                skipped_missing.append(res)
            elif res.get("removed"):
                removed.append(res)
            elif not res.get("ok"):
                failed.append(res)

    return {
        "ok": len(failed) == 0,
        "dry_run": bool(dry_run),
        "plugin_root": str(root),
        "scanned_dirs": [str(d) for d in scan_dirs],
        "found": [str(p) for p in targets],
        "removed": removed,
        "skipped_missing": skipped_missing,
        "failed": failed,
        "removed_count": len(removed),
        "failed_count": len(failed),
    }


def run_zero_touch_convergence_cycle(
    repo_root: Path | str,
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    move_fn: Callable[[Path, Path], Any] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Run a deterministic, idempotent zero-touch eviction & sweep convergence pass.

    Combines shadow plugin eviction, stale untracked ``*.egg-info`` eviction,
    and stale ``~*`` temp directory sweeping without modifying unrelated files
    or requiring interactive input.
    """
    resolved_repo = Path(repo_root)
    resolved_plugins = Path(plugins_dir)
    errors: list[str] = []

    shadow_res = evict_shadow_plugin_dirs_resilient(
        resolved_plugins,
        dry_run=dry_run,
        max_attempts=max_retries,
        retry_delay_s=retry_delay_s,
        move_fn=move_fn,
    )
    if not shadow_res.get("ok", True):
        errors.append(f"shadow_eviction_failed:{shadow_res.get('error', '')}")

    egg_res = evict_stale_untracked_egg_info_dirs(
        resolved_repo,
        dry_run=dry_run,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        remove_fn=remove_fn,
    )
    if not egg_res.get("ok", True):
        errors.append(f"stale_egg_info_eviction_failed:{len(egg_res.get('failed', []))}")

    live_plugin = resolved_plugins / "fractalpus"
    tilde_res = sweep_stale_tilde_temp_dirs(
        live_plugin,
        dry_run=dry_run,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        remove_fn=remove_fn,
    )
    if not tilde_res.get("ok", True):
        errors.append(f"tilde_sweep_failed:{tilde_res.get('failed_count', 0)}")

    ok = (
        len(errors) == 0
        and bool(shadow_res.get("ok", False))
        and bool(egg_res.get("ok", False))
        and bool(tilde_res.get("ok", False))
    )
    converged = (
        ok
        and not bool(shadow_res.get("deferred"))
        and not bool(egg_res.get("failed"))
        and not bool(tilde_res.get("failed"))
    )
    return {
        "ok": ok,
        "converged": converged,
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "shadow_eviction": shadow_res,
        "stale_egg_info": egg_res,
        "tilde_sweep": tilde_res,
        "errors": errors,
    }


_HOLLOW_PROBE_SCRIPT = (
    "import importlib.util, json\n"
    "res = {'pkg_found': False, 'origin': None, 'submodule_search_locations': [], "
    "'cli_found': False, 'cli_error': None, 'hollow': False}\n"
    "try:\n"
    "    spec = importlib.util.find_spec('fractalpus')\n"
    "    if spec is not None:\n"
    "        res['pkg_found'] = True\n"
    "        res['origin'] = spec.origin\n"
    "        locs = list(spec.submodule_search_locations or [])\n"
    "        res['submodule_search_locations'] = [str(p) for p in locs]\n"
    "except ModuleNotFoundError as exc:\n"
    "    res['cli_error'] = str(exc)\n"
    "try:\n"
    "    cli_spec = importlib.util.find_spec('fractalpus.cli')\n"
    "    res['cli_found'] = cli_spec is not None\n"
    "except ModuleNotFoundError as exc:\n"
    "    res['cli_found'] = False\n"
    "    res['cli_error'] = str(exc)\n"
    "res['hollow'] = bool(res['pkg_found'] and res['origin'] is None and not res['cli_found'])\n"
    "print(json.dumps(res))\n"
)


def _discover_path_executables(path_env: str | None) -> tuple[list[str], list[str]]:
    raw_path = path_env if path_env is not None else os.environ.get("PATH", "")
    python_names = ("python.exe", "python3.exe", "python", "python3") if os.name == "nt" else ("python", "python3")
    cli_names = ("fractalpus.exe", "fractalpus.cmd", "fractalpus.bat", "fractalpus") if os.name == "nt" else ("fractalpus",)
    pythons: list[str] = []
    clis: list[str] = []
    seen_py: set[str] = set()
    seen_cli: set[str] = set()

    for entry in raw_path.split(os.pathsep):
        directory = entry.strip().strip('"')
        if not directory:
            continue
        dir_path = Path(directory)
        if not dir_path.is_dir():
            continue
        for name in python_names:
            cand = dir_path / name
            if cand.is_file():
                key = os.path.normcase(str(cand))
                if key not in seen_py:
                    seen_py.add(key)
                    pythons.append(str(cand))
        for name in cli_names:
            cand = dir_path / name
            if cand.is_file():
                key = os.path.normcase(str(cand))
                if key not in seen_cli:
                    seen_cli.add(key)
                    clis.append(str(cand))
    return pythons, clis


def _extract_wrapper_python(wrapper_path: Path) -> tuple[str | None, str | None]:
    try:
        raw = wrapper_path.read_bytes()[:4096]
    except OSError as exc:
        return None, f"wrapper_read_error:{wrapper_path}:{exc}"
    text = raw.decode("utf-8", errors="ignore")
    first_line = text.splitlines()[0].strip() if text else ""
    if first_line.startswith("#!"):
        shebang = first_line[2:].strip()
        if shebang:
            parts = shebang.split()
            if parts:
                exe = parts[0]
                if os.path.basename(exe).lower() == "env" and len(parts) > 1:
                    return parts[1], None
                return exe, None
    return None, None


def _probe_python_executable(exe: str, timeout_s: float) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kind": "python",
        "executable": exe,
        "ok": False,
        "hollow": False,
        "origin": None,
        "cli_found": False,
        "submodule_search_locations": [],
        "error": None,
    }
    try:
        proc = subprocess.run(
            [exe, "-B", "-c", _HOLLOW_PROBE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record
    if proc.returncode != 0:
        record["error"] = (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()
        return record
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        record["error"] = f"invalid_probe_output: {exc}"
        return record
    record["ok"] = True
    record["origin"] = payload.get("origin")
    record["cli_found"] = bool(payload.get("cli_found"))
    record["submodule_search_locations"] = list(payload.get("submodule_search_locations") or [])
    record["hollow"] = bool(payload.get("hollow"))
    if payload.get("cli_error"):
        record["cli_error"] = str(payload["cli_error"])
    return record


def probe_hollow_namespaces(
    *,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Probe Python executables, ``fractalpus`` wrappers on ``PATH``, and ``site-packages`` for hollow PEP-420 namespaces."""
    probed: list[dict[str, Any]] = []
    hollow_detected: list[dict[str, Any]] = []
    skipped_real: list[dict[str, Any]] = []
    errors: list[str] = []

    path_pythons, path_clis = _discover_path_executables(path_env)
    py_list: list[str] = []
    seen_py: set[str] = set()
    for raw_exe in list(python_executables or []) + path_pythons:
        exe_str = str(raw_exe)
        key = os.path.normcase(exe_str)
        if key in seen_py:
            continue
        seen_py.add(key)
        py_list.append(exe_str)

    for exe in py_list:
        rec = _probe_python_executable(exe, timeout_s=timeout_s)
        probed.append(rec)
        if rec.get("error"):
            errors.append(f"python_probe_failed:{exe}:{rec['error']}")
        if rec.get("hollow"):
            hollow_detected.append(
                {
                    "kind": "python",
                    "executable": exe,
                    "origin": rec.get("origin"),
                    "cli_found": rec.get("cli_found"),
                    "submodule_search_locations": rec.get("submodule_search_locations", []),
                }
            )

    for cli_path in path_clis:
        target_py, wrap_err = _extract_wrapper_python(Path(cli_path))
        cli_rec: dict[str, Any] = {
            "kind": "fractalpus_cli",
            "executable": cli_path,
            "target_python": target_py,
            "ok": wrap_err is None,
            "hollow": False,
            "error": wrap_err,
        }
        if wrap_err is not None:
            errors.append(wrap_err)
        elif target_py:
            target_probe = _probe_python_executable(target_py, timeout_s=timeout_s)
            cli_rec["ok"] = bool(target_probe.get("ok"))
            cli_rec["cli_found"] = bool(target_probe.get("cli_found"))
            cli_rec["hollow"] = bool(target_probe.get("hollow"))
            if target_probe.get("error"):
                cli_rec["error"] = target_probe["error"]
                errors.append(f"wrapper_target_probe_failed:{cli_path}:{target_probe['error']}")
            if cli_rec["hollow"] or (cli_rec["ok"] and not cli_rec.get("cli_found")):
                hollow_detected.append(
                    {
                        "kind": "fractalpus_cli",
                        "executable": cli_path,
                        "target_python": target_py,
                        "cli_found": bool(cli_rec.get("cli_found")),
                        "hollow": bool(cli_rec["hollow"]),
                    }
                )
        probed.append(cli_rec)

    sp_dirs = _discover_site_packages_dirs(site_packages_dirs, plugins_dir=plugins_dir)
    for sp_dir in sp_dirs:
        pkg_dir = sp_dir / "fractalpus"
        if not pkg_dir.exists() and not is_link(pkg_dir):
            continue
        if is_link(pkg_dir):
            skipped_real.append({"path": str(pkg_dir), "reason": "symlink"})
            continue
        if not pkg_dir.is_dir():
            continue
        has_init = (pkg_dir / "__init__.py").is_file()
        has_cli = (pkg_dir / "cli.py").is_file()
        if has_init or has_cli:
            skipped_real.append(
                {
                    "path": str(pkg_dir),
                    "reason": "real_package",
                    "has_init": has_init,
                    "has_cli": has_cli,
                }
            )
            continue
        hollow_entry = {
            "kind": "site_packages_dir",
            "site_packages_dir": str(sp_dir),
            "path": str(pkg_dir),
            "has_init": False,
            "has_cli": False,
        }
        probed.append(hollow_entry)
        hollow_detected.append(hollow_entry)

    return {
        "ok": len(errors) == 0 and len(hollow_detected) == 0,
        "probed": probed,
        "hollow_detected": hollow_detected,
        "skipped_real": skipped_real,
        "errors": errors,
    }


def heal_hollow_namespaces(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    plugins_dir: Path | str | None = None,
    quarantine_dir: Path | str | None = None,
    dry_run: bool = False,
    move_fn: Callable[[str | Path, str | Path], Any] | None = None,
) -> dict[str, Any]:
    """Safely quarantine hollow PEP-420 ``fractalpus/`` namespace directories."""
    probe = probe_hollow_namespaces(
        python_executables=python_executables,
        path_env=path_env,
        site_packages_dirs=site_packages_dirs,
        plugins_dir=plugins_dir,
    )
    probed = list(probe["probed"])
    hollow_detected = list(probe["hollow_detected"])
    skipped_real = list(probe["skipped_real"])
    errors = list(probe["errors"])
    quarantined: list[dict[str, Any]] = []
    mover = move_fn if move_fn is not None else shutil.move
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for entry in hollow_detected:
        if entry.get("kind") != "site_packages_dir":
            continue
        src = Path(entry["path"])
        sp_dir = Path(entry["site_packages_dir"])
        if is_link(src):
            skipped_real.append({"path": str(src), "reason": "symlink"})
            continue
        if (src / "__init__.py").is_file() or (src / "cli.py").is_file():
            skipped_real.append({"path": str(src), "reason": "real_package"})
            continue
        if quarantine_dir is not None:
            dest_root = Path(quarantine_dir)
        else:
            dest_root = sp_dir / ".fractalpus_hollow_quarantine"
        dest = dest_root / f"{timestamp}_{src.name}"
        if dry_run:
            quarantined.append(
                {
                    "source": str(src),
                    "destination": str(dest),
                    "dry_run": True,
                }
            )
            continue
        try:
            dest_root.mkdir(parents=True, exist_ok=True)
            mover(str(src), str(dest))
            quarantined.append(
                {
                    "source": str(src),
                    "destination": str(dest),
                    "dry_run": False,
                }
            )
        except (OSError, shutil.Error, RuntimeError) as exc:
            errors.append(f"hollow_quarantine_failed:{src}:{type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "healed": len(quarantined) > 0 and not dry_run,
        "dry_run": bool(dry_run),
        "probed": probed,
        "hollow_detected": hollow_detected,
        "quarantined": quarantined,
        "skipped_real": skipped_real,
        "errors": errors,
    }
