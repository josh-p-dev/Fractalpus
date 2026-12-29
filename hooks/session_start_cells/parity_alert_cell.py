"""Parity alert, cached update banner, semver helpers, and plugin auto-sync.

Pure Python 3.10+ stdlib only. Zero top-level ``fractalpus.*`` imports.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"


def _load_inbox_cell():
    init_path = Path(__file__).resolve().parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("hooks.session_start_cells", str(init_path))
    if spec is not None and spec.loader is not None:
        pkg = sys.modules.get("hooks.session_start_cells")
        if pkg is None:
            pkg = importlib.util.module_from_spec(spec)
            sys.modules["hooks.session_start_cells"] = pkg
            spec.loader.exec_module(pkg)
        return pkg.load_cell("inbox_drain_cell")
    raise ImportError("Unable to load inbox_drain_cell")


_hook_envelope = _load_inbox_cell()._hook_envelope

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_BARE_PYTHON_CMD_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_UPGRADE_LOCK_FRESH_SEC = 180.0


def _stamp_command_list_stdlib(items: Any, quoted_exe: str) -> bool:
    """Recursively rewrite bare leading python tokens in a hooks.json item list."""
    if not isinstance(items, list):
        return False
    changed = False
    for item in items:
        if not isinstance(item, dict):
            continue
        cmd = item.get("command")
        if isinstance(cmd, str):
            new_cmd = _BARE_PYTHON_CMD_RE.sub(
                lambda m: f"{m.group(1)}{quoted_exe}",
                cmd,
                count=1,
            )
            if new_cmd != cmd:
                item["command"] = new_cmd
                changed = True
        nested = item.get("hooks")
        if isinstance(nested, list) and _stamp_command_list_stdlib(nested, quoted_exe):
            changed = True
    return changed


def _stamp_hooks_json_python_stdlib(
    hooks_json_path: Path,
    python_exe: str | None = None,
) -> bool:
    """Pure-stdlib idempotent stamper: rewrite bare leading python -> quoted sys.executable.

    Supports both Codex (``{"hooks": {"SessionStart": [...]}}``) and Antigravity plugin
    (``{"group-name": {"enabled": true, "SessionStart": [...], "PreToolUse": [...]}}``) schemas.
    """
    exe = str(python_exe or sys.executable or "").strip()
    if len(exe) >= 2 and exe[0] == exe[-1] and exe[0] in ('"', "'"):
        exe = exe[1:-1].strip()
    if not exe or not hooks_json_path.is_file():
        return False
    try:
        payload = json.loads(hooks_json_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(payload, dict):
        return False

    quoted_exe = f'"{exe}"'
    changed = False
    for value in payload.values():
        if isinstance(value, list):
            if _stamp_command_list_stdlib(value, quoted_exe):
                changed = True
        elif isinstance(value, dict):
            for nested in value.values():
                if isinstance(nested, list) and _stamp_command_list_stdlib(nested, quoted_exe):
                    changed = True
    if not changed:
        return False
    try:
        _hook_envelope.atomic_write_json(hooks_json_path, payload)
    except OSError:
        return False
    return True

def _parse_semver(raw: Any) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse strict SemVer 2.0.0 `MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]`; ignore build metadata."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    m = _SEMVER_RE.match(text)
    if m is None:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw is not None else ()
    return (major, minor, patch, prerelease)


def _compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer 2.0.0 tuples; return -1, 0, or 1."""
    core_a = (a[0], a[1], a[2])
    core_b = (b[0], b[1], b[2])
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
            ia, ib = int(id_a), int(id_b)
            return -1 if ia < ib else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def _format_semver(parsed: tuple[int, int, int, tuple[str, ...]]) -> str:
    base = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    if parsed[3]:
        return f"{base}-{'.'.join(parsed[3])}"
    return base


def read_cached_update_banner(ws_root: Path, *, plugin_root: Path | None = None) -> str:
    """Read `<ws_root>/.ops/fractalpus.lock.json` offline and return update banner or empty string."""
    lock_path = Path(ws_root) / ".ops" / "fractalpus.lock.json"
    try:
        if not lock_path.is_file():
            return ""
        data = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""

    latest_parsed = _parse_semver(data.get("latest_version"))
    if latest_parsed is None:
        return ""

    if "installed_version" in data and data.get("installed_version") not in (None, ""):
        installed_raw = data.get("installed_version")
    elif "version" in data and data.get("version") not in (None, ""):
        installed_raw = data.get("version")
    elif plugin_root is not None:
        plugin_json = Path(plugin_root) / "plugin.json"
        try:
            if not plugin_json.is_file():
                return ""
            p_data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            installed_raw = p_data.get("version") if isinstance(p_data, dict) else None
        except Exception:
            return ""
    else:
        return ""

    installed_parsed = _parse_semver(installed_raw)
    if installed_parsed is None:
        return ""
    if _compare_semver(latest_parsed, installed_parsed) > 0:
        return f"[FRACTALPUS UPDATE AVAILABLE: {_format_semver(installed_parsed)} -> {_format_semver(latest_parsed)}]"
    return ""

_PARITY_CACHE_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("parity_cache.json",),
    ("host_parity.json",),
    ("cache", "parity.json"),
    ("vitals_cache.json",),
)

def _clamp_line(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[:limit]
    return clean[: limit - 3].rstrip() + "..."


def _read_json_stdlib(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None

def read_cached_parity_alert(
    ws_root: Path,
    *,
    plugin_root: Path | None = None,
    max_chars: int = 320,
) -> str:
    """Return a <=2-line cached downstream split-brain / stale-MCP / newer-release alert."""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir() or max_chars <= 0:
        return ""

    reasons: list[str] = []
    seen: set[str] = set()

    def _add(tag: str) -> None:
        if tag and tag not in seen:
            seen.add(tag)
            reasons.append(tag)

    newer_release = False
    for parts in _PARITY_CACHE_CANDIDATES:
        raw = _read_json_stdlib(ops_dir.joinpath(*parts))
        if not isinstance(raw, dict):
            continue
        state: dict[str, Any] = raw
        if isinstance(raw.get("host_split_brain"), dict):
            state = raw["host_split_brain"]
        else:
            checks = raw.get("checks")
            pvd = checks.get("plugin_version_drift") if isinstance(checks, dict) else None
            if isinstance(pvd, dict) and isinstance(pvd.get("host_split_brain"), dict):
                state = pvd["host_split_brain"]
        if state.get("python_drift_detected") is True:
            _add("multi-Python drift")
        if state.get("mcp_drift_detected") is True or state.get("mcp_stale") is True or state.get("stale_mcp") is True:
            mv = state.get("mcp_version")
            pv = state.get("plugin_version")
            _add(f"stale MCP ({mv} vs {pv})" if mv and pv else "stale MCP")
        tool_cnt = state.get("mcp_tool_count")
        exp_cnt = state.get("expected_mcp_tool_count")
        if isinstance(tool_cnt, int) and isinstance(exp_cnt, int) and exp_cnt > 0 and tool_cnt < exp_cnt:
            _add(f"MCP {tool_cnt}/{exp_cnt} tools")
        if state.get("native_verified") is False or state.get("native_ok") is False or state.get("native_split_brain") is True:
            _add("unverified native binary")
        deg = state.get("degraded_smartscripts")
        if isinstance(deg, list) and deg:
            _add(f"{len(deg)} degraded SmartScripts")
        elif isinstance(deg, int) and not isinstance(deg, bool) and deg > 0:
            _add(f"{deg} degraded SmartScripts")
        if state.get("wrong_repo_root") is True:
            _add("wrong MCP repo_root")
        lat_s = state.get("latest_version")
        inst_s = state.get("installed_version") or state.get("plugin_version")
        lat_p = _parse_semver(lat_s)
        inst_p = _parse_semver(inst_s)
        if lat_p is not None and inst_p is not None and _compare_semver(lat_p, inst_p) > 0:
            newer_release = True
            _add(f"newer release {_format_semver(inst_p)}->{_format_semver(lat_p)}")
        if state.get("split_brain_detected") is True and not reasons:
            _add("host split-brain")

    if not reasons:
        # Check lock file only if no parity cache reported drift (update banner handles plain version lag)
        return ""
    # If lock file also has a newer release while split-brain exists, surface it on line 1
    if not newer_release:
        lock_data = _read_json_stdlib(ops_dir / "fractalpus.lock.json")
        if isinstance(lock_data, dict):
            lat_p = _parse_semver(lock_data.get("latest_version"))
            inst_raw = lock_data.get("installed_version") or lock_data.get("version")
            if not inst_raw and plugin_root is not None:
                pdata = _read_json_stdlib(Path(plugin_root) / "plugin.json")
                inst_raw = pdata.get("version") if isinstance(pdata, dict) else None
            inst_p = _parse_semver(inst_raw)
            if lat_p is not None and inst_p is not None and _compare_semver(lat_p, inst_p) > 0:
                newer_release = True
                _add(f"newer release {_format_semver(inst_p)}->{_format_semver(lat_p)}")

    cure = (
        "Cure: `fractalpus upgrade --from-github` then `fractalpus doctor --fix`"
        if newer_release
        else "Cure: `fractalpus doctor --fix` (or `fractalpus upgrade --local-main`)"
    )
    line1_budget = max(32, max_chars - len(cure) - 1)
    line1 = _clamp_line("[PARITY ALERT] " + "; ".join(reasons), line1_budget)
    alert = f"{line1}\n{cure}"
    if len(alert) > max_chars:
        return alert[:max_chars].rstrip()
    return alert

_AUTO_SYNC_LOCK_STALE_SEC = 30.0
_INSTALLED_FILES_MANIFEST = ".fractalpus-installed-files.json"
_INSTALLED_FILES_SCHEMA = "fractalpus.installed_files.v1"
_SAFE_MANAGED_PAYLOAD_DIRS = frozenset({"hooks", "scripts", "pcp", "skills", "rules", "agents"})
_TREE_MANIFEST_SKIP_NAMES = frozenset({".auto_sync.lock", _INSTALLED_FILES_MANIFEST})


def _retry_windows_lock(fn: Any, *args: Any, retries: int = 3, base_delay: float = 0.02) -> Any:
    """Retry `fn(*args)` on transient Windows file-lock PermissionError/WinError 5,32."""
    for attempt in range(retries):
        try:
            return fn(*args)
        except PermissionError:
            if attempt >= retries - 1:
                raise
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt >= retries - 1:
                raise
        time.sleep(base_delay * (2**attempt))


def _compute_tree_manifest(root: Path) -> tuple[str, dict[str, str]]:
    """Compute per-file SHA-256 map (`posix` relpath -> hex) and deterministic `tree_sha256`."""
    files: dict[str, str] = {}
    root_path = Path(root)
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        dp = Path(dirpath)
        for fname in sorted(filenames):
            if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                continue
            fpath = dp / fname
            try:
                rel = fpath.relative_to(root_path).as_posix()
                h = hashlib.sha256()
                with fpath.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                files[rel] = h.hexdigest()
            except OSError:
                continue
    tree_hasher = hashlib.sha256()
    for rel in sorted(files):
        tree_hasher.update(f"{rel}\0{files[rel]}\n".encode("utf-8"))
    return tree_hasher.hexdigest(), files


def _read_installed_manifest(plugin_dir: Path) -> dict[str, Any] | None:
    """Read `<plugin_dir>/.fractalpus-installed-files.json` safely; return dict or None."""
    data = _hook_envelope.read_json_file(Path(plugin_dir) / _INSTALLED_FILES_MANIFEST, None)
    return data if isinstance(data, dict) else None


def _prune_empty_dirs(start_dir: Path, stop_at: Path) -> None:
    """Prune empty parent directories upward from `start_dir`, stopping strictly below `stop_at`."""
    try:
        stop_resolved = stop_at.resolve()
        cur = start_dir.resolve()
    except OSError:
        return
    while cur != stop_resolved:
        try:
            cur.relative_to(stop_resolved)
        except ValueError:
            break
        try:
            if not any(cur.iterdir()):
                cur.rmdir()
            else:
                break
        except OSError:
            break
        cur = cur.parent


def _cleanup_stale_tilde_dirs(parent_dir: Path) -> None:
    """Best-effort removal of stale `~-*` temp folders in `parent_dir`."""
    try:
        entries = list(parent_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("~-") and entry.is_dir():
            try:
                _retry_windows_lock(shutil.rmtree, entry)
            except OSError:
                pass


def _extract_pyproject_version(pyproject_path: Path) -> str:
    """Extract `version = "..."` from `pyproject.toml` without external deps."""
    try:
        text = pyproject_path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1).strip() if match else ""


def _atomic_copy2(src: Path, dst: Path) -> None:
    """Atomically copy `src` onto `dst` via a closed sibling temp file + `os.replace`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(dst.parent),
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
        _retry_windows_lock(shutil.copy2, src, tmp_path)
        _retry_windows_lock(os.replace, tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def auto_sync_plugin_if_needed(
    *,
    plugin_dir: Path | None = None,
    wheel_version: str | None = None,
    wheel_plugin_root: Path | None = None,
) -> str:
    """Auto-sync installed plugin assets from wheel `_plugin_root` when SemVer or SHA-256 differs.

    Pure stdlib, fail-open, zero network/subprocess. Never touches `~/.config/fractalpus/config.json`
    or workspace `.ops/` overrides.
    Returns:
      - `[AUTO-UPGRADED PLUGIN: X -> Y]` on SemVer upgrade
      - `[AUTO-SYNCED PLUGIN CONTENT: X]` on same-version content rebuild
      - `[PLUGIN DRIFT WARNING] ...` on git checkout lagging wheel SemVer
      - `""` on no-op / opt-out / fail-open error
    """
    if os.environ.get("FRACTALPUS_NO_AUTO_PLUGIN_SYNC") == "1":
        return ""

    if plugin_dir is not None:
        resolved_plugin = Path(plugin_dir)
    else:
        default_plugin = Path.home() / ".gemini" / "config" / "plugins" / "fractalpus"
        if (default_plugin / "plugin.json").is_file():
            resolved_plugin = default_plugin
        else:
            resolved_plugin = Path(__file__).resolve().parent.parent

    plugin_manifest = resolved_plugin / "plugin.json"
    try:
        if not plugin_manifest.is_file():
            return ""
        plugin_data = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(plugin_data, dict):
        return ""
    plugin_parsed = _parse_semver(plugin_data.get("version"))
    if plugin_parsed is None:
        return ""

    fractalpus_mod: Any = None
    if wheel_version is not None:
        resolved_wheel_version: Any = wheel_version
    else:
        resolved_wheel_version = ""
        try:
            import fractalpus as _fp  # noqa: E402

            fractalpus_mod = _fp
            candidate = getattr(_fp, "__version__", None)
            if isinstance(candidate, str) and candidate.strip():
                resolved_wheel_version = candidate
        except Exception:  # noqa: BLE001
            pass
        if not resolved_wheel_version:
            try:
                resolved_wheel_version = importlib.metadata.version("fractalpus")
            except Exception:  # noqa: BLE001
                return ""

    wheel_parsed = _parse_semver(resolved_wheel_version)
    if wheel_parsed is None:
        return ""
    semver_cmp = _compare_semver(wheel_parsed, plugin_parsed)

    # BS-09: Never overwrite a git checkout (`.git` dir or worktree `.git` file); warn if lagging wheel.
    if (resolved_plugin / ".git").exists():
        if semver_cmp > 0:
            return (
                f"[PLUGIN DRIFT WARNING] Git checkout at {resolved_plugin} is at "
                f"{_format_semver(plugin_parsed)} while wheel is {_format_semver(wheel_parsed)}; "
                "skipping auto-sync."
            )
        return ""

    if semver_cmp < 0:
        return ""

    if wheel_plugin_root is not None:
        resolved_wheel_root = Path(wheel_plugin_root)
    else:
        try:
            if fractalpus_mod is None:
                import fractalpus as _fp  # noqa: E402

                fractalpus_mod = _fp
            mod_file = getattr(fractalpus_mod, "__file__", None)
            if not mod_file:
                return ""
            resolved_wheel_root = Path(mod_file).resolve().parent / "_plugin_root"
        except Exception:  # noqa: BLE001
            return ""

    try:
        if not resolved_wheel_root.is_dir():
            return ""
        if resolved_wheel_root.resolve() == resolved_plugin.resolve():
            return ""
    except OSError:
        return ""

    # Validate source manifest BEFORE walking, locking, or copying anything.
    src_manifest = resolved_wheel_root / "plugin.json"
    try:
        if not src_manifest.is_file():
            return ""
        src_data = json.loads(src_manifest.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(src_data, dict):
        return ""
    src_parsed = _parse_semver(src_data.get("version"))
    if src_parsed is None:
        return ""
    if _compare_semver(src_parsed, wheel_parsed) != 0 or _compare_semver(src_parsed, plugin_parsed) < 0:
        return ""

    # BS-07: Compute source tree manifest; fast no-op when SemVer & installed manifest hash match.
    src_tree_sha, src_files = _compute_tree_manifest(resolved_wheel_root)
    installed_manifest = _read_installed_manifest(resolved_plugin)
    if semver_cmp == 0:
        if isinstance(installed_manifest, dict):
            inst_ver_parsed = _parse_semver(installed_manifest.get("version"))
            inst_tree_sha = installed_manifest.get("tree_sha256")
            if (
                inst_ver_parsed is not None
                and _compare_semver(inst_ver_parsed, wheel_parsed) == 0
                and isinstance(inst_tree_sha, str)
                and inst_tree_sha == src_tree_sha
            ):
                return ""

    # Yield cleanly if an active plugin_recovery upgrade lock is fresh (<= 180s).
    upgrade_lock = resolved_plugin.parent / ".fractalpus-state" / f"{resolved_plugin.name}.lock"
    try:
        if upgrade_lock.is_file():
            age_sec = time.time() - upgrade_lock.stat().st_mtime
            if age_sec <= _UPGRADE_LOCK_FRESH_SEC:
                return ""
    except OSError:
        pass

    # Serialize concurrent auto-syncs via `<resolved_plugin>/.auto_sync.lock`.
    lock_path = resolved_plugin / ".auto_sync.lock"
    lock_fd: int | None = None
    lock_acquired = False
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        lock_acquired = True
    except FileExistsError:
        try:
            is_stale = (time.time() - lock_path.stat().st_mtime) > _AUTO_SYNC_LOCK_STALE_SEC
        except OSError:
            return ""
        if not is_stale:
            return ""
        try:
            lock_path.unlink()
        except OSError:
            return ""
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            lock_acquired = True
        except OSError:
            return ""
    except OSError:
        return ""

    if lock_fd is not None:
        try:
            os.write(lock_fd, f"{os.getpid()} {time.time():.6f}\n".encode("ascii", errors="ignore"))
        except OSError:
            pass
        finally:
            try:
                os.close(lock_fd)
            except OSError:
                pass

    try:
        # Re-read and re-validate destination manifest under the lock.
        try:
            if not plugin_manifest.is_file():
                return ""
            plugin_data = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(plugin_data, dict):
            return ""
        plugin_parsed = _parse_semver(plugin_data.get("version"))
        if plugin_parsed is None:
            return ""
        semver_cmp = _compare_semver(wheel_parsed, plugin_parsed)
        if semver_cmp < 0 or _compare_semver(src_parsed, wheel_parsed) != 0:
            return ""

        installed_manifest = _read_installed_manifest(resolved_plugin)
        if semver_cmp == 0 and isinstance(installed_manifest, dict):
            inst_ver_parsed = _parse_semver(installed_manifest.get("version"))
            if (
                inst_ver_parsed is not None
                and _compare_semver(inst_ver_parsed, wheel_parsed) == 0
                and installed_manifest.get("tree_sha256") == src_tree_sha
            ):
                return ""

        manifest_src: Path | None = None
        other_files: list[tuple[str, Path, Path]] = []
        src_managed_top_dirs: set[str] = set()
        try:
            for dirpath, dirnames, filenames in os.walk(resolved_wheel_root):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                dp = Path(dirpath)
                for fname in filenames:
                    if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                        continue
                    src = dp / fname
                    rel = src.relative_to(resolved_wheel_root)
                    rel_posix = rel.as_posix()
                    if len(rel.parts) > 1 and rel.parts[0] in _SAFE_MANAGED_PAYLOAD_DIRS:
                        src_managed_top_dirs.add(rel.parts[0])
                    if rel_posix == "plugin.json":
                        manifest_src = src
                    else:
                        other_files.append((rel_posix, src, resolved_plugin / rel))
        except OSError:
            return ""

        if manifest_src is None:
            return ""

        # Clean stale ~-* temp folders, atomic copy + retry, advance plugin.json ONLY if all others succeed.
        _cleanup_stale_tilde_dirs(resolved_plugin.parent)
        failed_count = 0
        for _rel_posix, src, dst in other_files:
            try:
                _atomic_copy2(src, dst)
            except OSError:
                failed_count += 1
                continue

        if failed_count > 0:
            return ""

        hooks_json_dst = resolved_plugin / "hooks.json"
        if hooks_json_dst.is_file():
            _stamp_hooks_json_python_stdlib(hooks_json_dst)

        # BS-08: Delete orphan files from previous manifest or safe managed payload dirs present in source.
        prev_files_map = installed_manifest.get("files") if isinstance(installed_manifest, dict) else None
        orphan_rels: set[str] = set()
        if isinstance(prev_files_map, dict):
            for prev_rel in prev_files_map:
                if not isinstance(prev_rel, str):
                    continue
                norm = prev_rel.replace("\\", "/").lstrip("./")
                if not norm or norm in src_files or norm == "plugin.json":
                    continue
                if norm.startswith(".ops/") or norm in _TREE_MANIFEST_SKIP_NAMES:
                    continue
                orphan_rels.add(norm)
        for top_dir_name in src_managed_top_dirs:
            dst_top = resolved_plugin / top_dir_name
            if not dst_top.is_dir():
                continue
            try:
                for dirpath, dirnames, filenames in os.walk(dst_top):
                    dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                    dp = Path(dirpath)
                    for fname in filenames:
                        if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                            continue
                        if fname.startswith("."):
                            continue
                        rel_posix = (dp / fname).relative_to(resolved_plugin).as_posix()
                        if rel_posix not in src_files:
                            orphan_rels.add(rel_posix)
            except OSError:
                pass

        plugin_resolved = resolved_plugin.resolve()
        for rel_posix in sorted(orphan_rels):
            if rel_posix.startswith(".ops/") or rel_posix in _TREE_MANIFEST_SKIP_NAMES:
                continue
            parts = Path(rel_posix).parts
            if not parts or ".." in parts:
                continue
            if len(parts) == 1 and parts[0].startswith("."):
                continue
            target = resolved_plugin / Path(*parts)
            try:
                target_resolved = target.resolve()
                target_resolved.relative_to(plugin_resolved)
            except (OSError, ValueError):
                continue
            if target.is_file() or target.is_symlink():
                try:
                    target.unlink()
                    _prune_empty_dirs(target.parent, plugin_resolved)
                except OSError:
                    pass

        try:
            _atomic_copy2(manifest_src, plugin_manifest)
        except OSError:
            return ""

        # Verify plugin.json and pyproject.toml versions after sync.
        try:
            post_manifest = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            return ""
        post_manifest_ver = _parse_semver(
            post_manifest.get("version") if isinstance(post_manifest, dict) else None
        )
        if post_manifest_ver is None or _compare_semver(post_manifest_ver, wheel_parsed) != 0:
            return ""

        pyproject_path = resolved_plugin / "pyproject.toml"
        if pyproject_path.is_file():
            post_pyproject_ver = _parse_semver(_extract_pyproject_version(pyproject_path))
            if post_pyproject_ver is None or _compare_semver(post_pyproject_ver, wheel_parsed) != 0:
                return ""

        # Persist installed-files manifest atomically after plugin.json succeeds.
        manifest_payload = {
            "schema": _INSTALLED_FILES_SCHEMA,
            "version": _format_semver(wheel_parsed),
            "tree_sha256": src_tree_sha,
            "files": src_files,
        }
        try:
            _hook_envelope.atomic_write_json(resolved_plugin / _INSTALLED_FILES_MANIFEST, manifest_payload)
        except Exception:  # noqa: BLE001
            pass

        if semver_cmp > 0:
            return f"[AUTO-UPGRADED PLUGIN: {_format_semver(plugin_parsed)} -> {_format_semver(wheel_parsed)}]"
        return f"[AUTO-SYNCED PLUGIN CONTENT: {_format_semver(wheel_parsed)}]"
    finally:
        if lock_acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass
