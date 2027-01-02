"""Split-brain parity and native-blood integrity doctor cell.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from ._common import (
    SCHEMA_VERSION,
    _load_disk_cache,
    _make_check,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _save_disk_cache,
    _sha256_file,
    windows_silent_subprocess_kwargs,
)

_DEFAULT_MIN_UNIFIED_MCP_TOOLS = 20
_NATIVE_SUMS_FILENAMES: tuple[str, ...] = ("fractalpus-native-SHA256SUMS.txt", "SHA256SUMS.txt")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})(?:\s+\*|\s+)(.+)$")
_NATIVE_SHA256_CACHE_NAME = "native_sha256_v1"
_PYTHON_VERSIONS_CACHE_NAME = "python_versions_v1"


def _file_stat_sig(path: Path) -> list[int] | None:
    """Return ``[st_mtime_ns, st_size]`` for a regular file, or ``None``."""
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _sha256_file_cached(
    path: Path,
    *,
    use_disk_cache: bool = False,
    repo_root: Path | None = None,
) -> str:
    """Compute SHA-256 of ``path``, reusing disk cache when ``(path, mtime_ns, size)`` matches."""
    if not use_disk_cache:
        return _sha256_file(path).lower()
    sig = _file_stat_sig(path)
    if sig is None:
        return _sha256_file(path).lower()
    key = os.path.normcase(os.path.abspath(str(path)))
    cache = _load_disk_cache(_NATIVE_SHA256_CACHE_NAME, repo_root=repo_root)
    entry = cache.get(key)
    if (
        isinstance(entry, dict)
        and entry.get("sig") == sig
        and isinstance(entry.get("sha256"), str)
        and len(entry["sha256"]) == 64
    ):
        return entry["sha256"].lower()
    digest = _sha256_file(path).lower()
    cache[key] = {"sig": sig, "sha256": digest}
    _save_disk_cache(_NATIVE_SHA256_CACHE_NAME, cache, repo_root=repo_root)
    return digest


def _lazy_detect_repo_version(root: Path) -> tuple[str | None, str | None]:
    fn = _resolve_attr("_detect_repo_version", None)
    if fn is None:
        from .env_parity import _detect_repo_version as fn
    return fn(root)


def _lazy_resolve_hook_canary_path(root: Path, plugins_dir: Path | None) -> Path | None:
    fn = _resolve_attr("_resolve_hook_canary_path", None)
    if fn is None:
        from .hooks_canary import _resolve_hook_canary_path as fn
    return fn(root, plugins_dir)


def _lazy_inspect_smartscripts_summary(root: Path) -> dict[str, Any]:
    fn = _resolve_attr("_inspect_smartscripts_summary", None)
    if fn is None:
        from .mcp_smartscripts import _inspect_smartscripts_summary as fn
    return fn(root)


def _norm_semver(raw: str | None) -> str:
    return str(raw or "").strip().lstrip("vV")


def _candidate_native_target_names(binary_path: Path) -> tuple[str, set[str]]:
    """Return ``(exact_name_lower, platform_alias_names_lower)`` for a native binary."""
    exact = binary_path.name.lower()
    aliases: set[str] = set()
    stem = binary_path.stem.lower()
    if stem in {"fractalpus-native", "fractalpus-nativew"}:
        ext = binary_path.suffix.lower()
        os_name = sys.platform.lower()
        if os_name.startswith("win"):
            os_tag = "windows"
            if not ext:
                ext = ".exe"
        elif os_name == "darwin":
            os_tag = "macos"
        else:
            os_tag = "linux"
        mach = platform.machine().strip().lower()
        arch_tag = "arm64" if mach in {"arm64", "aarch64"} else "x86_64"
        aliases.add(f"{stem}-{os_tag}-{arch_tag}{ext}")
    return exact, aliases


def _lookup_native_sums_entry(binary_path: Path) -> tuple[str | None, str | None, str | None]:
    """Resolve expected SHA-256 for ``binary_path`` (preferring prefixed sums, falling back to ``SHA256SUMS.txt``).

    Matches exact basename (including after stripping ``./`` or directory prefixes),
    and falls back to the host platform target filename (e.g., ``fractalpus-native-windows-x86_64.exe``).
    If the binary's parent has no sums manifest and ``binary_path`` is a symlink,
    also inspects ``binary_path.resolve().parent``.

    Returns ``(expected_sha256, source_filename, error)``.
    """
    search_dirs: list[Path] = [binary_path.parent]
    try:
        resolved_parent = binary_path.resolve().parent
        if resolved_parent != binary_path.parent:
            search_dirs.append(resolved_parent)
    except OSError:
        pass

    exact_name, alias_names = _candidate_native_target_names(binary_path)
    sums_dir: Path | None = None
    for cand_dir in search_dirs:
        if any((cand_dir / fname).is_file() for fname in _NATIVE_SUMS_FILENAMES):
            sums_dir = cand_dir
            break
    if sums_dir is None:
        return None, None, None

    found_exact: dict[str, tuple[str, str]] = {}
    found_alias: dict[str, tuple[str, str]] = {}
    for fname in _NATIVE_SUMS_FILENAMES:
        sums_path = sums_dir / fname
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
            entry_raw = m.group(2).strip().removeprefix("./")
            entry_base = entry_raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
            if entry_base == exact_name:
                if fname in found_exact and found_exact[fname][0] != digest:
                    return None, fname, f"duplicate_checksum_conflict:{fname}"
                found_exact[fname] = (digest, fname)
            elif entry_base in alias_names:
                if fname in found_alias and found_alias[fname][0] != digest:
                    return None, fname, f"duplicate_checksum_conflict:{fname}"
                found_alias[fname] = (digest, fname)

    found = found_exact if found_exact else found_alias
    if len(found) == 2:
        prefixed_name, generic_name = _NATIVE_SUMS_FILENAMES
        d0 = found[prefixed_name][0]
        d1 = found[generic_name][0]
        if d0 != d1:
            # When both manifests agree on the host platform target alias (e.g.
            # fractalpus-native-linux-x86_64) and that digest matches the prefixed
            # manifest's exact entry, prefer the prefixed manifest over a stale
            # bare-name entry in generic SHA256SUMS.txt.
            alias_consensus = (
                found is found_exact
                and len(found_alias) == 2
                and found_alias[prefixed_name][0] == found_alias[generic_name][0] == d0
            )
            if not alias_consensus:
                return None, None, "checksum_manifest_conflict"
    for fname in _NATIVE_SUMS_FILENAMES:
        if fname in found:
            return found[fname][0], fname, None
    return None, None, None


def _primary_pkg_sig() -> list[int] | None:
    """Return ``[st_mtime_ns, st_size]`` for the loaded ``fractalpus`` package init file."""
    pkg = sys.modules.get("fractalpus")
    if pkg is None:
        import importlib

        try:
            pkg = importlib.import_module("fractalpus")
        except ImportError:
            pkg = None
    pkg_file = getattr(pkg, "__file__", None) if pkg is not None else None
    if isinstance(pkg_file, str) and pkg_file:
        return _file_stat_sig(Path(pkg_file))
    return None


def _probe_python_fractalpus_versions(
    *,
    fast_mode: bool = False,
    use_disk_cache: bool | None = None,
) -> list[dict[str, Any]]:
    """Discover local Python interpreters on PATH (deduplicated, no WindowsApps stubs) and read fractalpus version."""
    import threading
    import time

    if use_disk_cache is None:
        use_disk_cache = bool(fast_mode)
    now_s = time.time()
    py_cache = _load_disk_cache(_PYTHON_VERSIONS_CACHE_NAME) if use_disk_cache else {}
    py_cache_dirty = False
    primary_pkg_sig = _primary_pkg_sig() if use_disk_cache else None

    candidates: list[str] = [sys.executable]
    # Discover interpreters live. Never launch an executable named by a disk cache.
    cmd = ["where.exe", "python"] if os.name == "nt" else ["which", "-a", "python3", "python"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=2.0,
            shell=False, check=False, **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout:
            candidates.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        self_canon = os.path.normcase(os.path.abspath(sys.executable))
    except OSError:
        self_canon = ""

    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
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
        deduped.append((canon, os.path.abspath(cand)))

    entries: list[dict[str, Any]] = []
    secondary_threads: list[tuple[int, threading.Thread]] = []
    secondary_results: dict[int, dict[str, Any]] = {}
    clean_env = dict(os.environ)
    clean_env["PYTHONPATH"] = ""

    def _probe_isolated(interp_path: str) -> dict[str, Any]:
        outcome: dict[str, Any] = {}
        try:
            probe = subprocess.run(
                [interp_path, "-I", "-B", "-c", "import fractalpus; print(getattr(fractalpus, '__version__', ''))"],
                cwd=tempfile.gettempdir(),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=1.5,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if probe.returncode == 0 and probe.stdout.strip():
                outcome["version"] = probe.stdout.strip()
                outcome["ok"] = True
            else:
                outcome["error"] = (probe.stderr or probe.stdout or "import_failed").strip()[:160]
        except (OSError, subprocess.TimeoutExpired) as exc:
            outcome["error"] = f"{type(exc).__name__}"
        return outcome

    def _probe_secondary(idx: int, interp_path: str) -> None:
        secondary_results[idx] = _probe_isolated(interp_path)

    for canon, abs_path in deduped:
        entry: dict[str, Any] = {"interpreter": abs_path, "version": None, "ok": False}
        idx = len(entries)
        entries.append(entry)
        exe_sig = _file_stat_sig(Path(abs_path)) if use_disk_cache else None
        if canon == self_canon:
            # In fast_mode, reuse cached primary version when (exe_sig, pkg_sig) match
            # and the entry is within TTL; otherwise probe isolated (-I -B) from tempdir
            # so running doctor from a repo CWD never masks stale site-packages.
            cached_self = py_cache.get(canon) if use_disk_cache else None
            if (
                use_disk_cache
                and isinstance(cached_self, dict)
                and exe_sig is not None
                and cached_self.get("sig") == exe_sig
                and cached_self.get("pkg_sig") == primary_pkg_sig
                and isinstance(cached_self.get("ts"), (int, float))
                and (now_s - float(cached_self["ts"])) < 60.0
                and isinstance(cached_self.get("ok"), bool)
            ):
                if cached_self["ok"] is True:
                    entry["version"] = cached_self.get("version")
                    entry["ok"] = True
                elif isinstance(cached_self.get("error"), str):
                    entry["error"] = cached_self["error"]
                entry["cache_hit"] = True
            else:
                outcome = _probe_isolated(abs_path)
                entry.update(outcome)
                if use_disk_cache and exe_sig is not None:
                    py_cache[canon] = {
                        "ok": outcome.get("ok") is True,
                        "version": outcome.get("version"),
                        "error": outcome.get("error"),
                        "sig": exe_sig,
                        "pkg_sig": primary_pkg_sig,
                        "ts": now_s,
                    }
                    py_cache_dirty = True
        else:
            cached_sec = py_cache.get(canon) if use_disk_cache else None
            if (
                isinstance(cached_sec, dict)
                and exe_sig is not None
                and cached_sec.get("sig") == exe_sig
                and isinstance(cached_sec.get("ts"), (int, float))
                and (now_s - float(cached_sec["ts"])) < 60.0
                and isinstance(cached_sec.get("ok"), bool)
            ):
                if cached_sec["ok"] is True:
                    entry["version"] = cached_sec.get("version")
                    entry["ok"] = True
                elif isinstance(cached_sec.get("error"), str):
                    entry["error"] = cached_sec["error"]
                entry["cache_hit"] = True
            else:
                t = threading.Thread(target=_probe_secondary, args=(idx, abs_path), daemon=True)
                t.start()
                secondary_threads.append((idx, t))

    if secondary_threads:
        deadline = time.monotonic() + 1.8
        for idx, t in secondary_threads:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
            outcome = secondary_results.get(idx)
            if outcome is not None:
                entries[idx].update(outcome)
            else:
                entries[idx]["error"] = "TimeoutExpired"
            if use_disk_cache:
                interp_abs = entries[idx]["interpreter"]
                canon_k = os.path.normcase(os.path.abspath(interp_abs))
                sec_sig = _file_stat_sig(Path(interp_abs))
                if sec_sig is not None:
                    py_cache[canon_k] = {
                        "ok": bool(outcome is not None and outcome.get("ok") is True),
                        "version": outcome.get("version") if outcome is not None else None,
                        "error": entries[idx].get("error"),
                        "sig": sec_sig,
                        "ts": now_s,
                    }
                    py_cache_dirty = True

    if use_disk_cache and py_cache_dirty:
        _save_disk_cache(_PYTHON_VERSIONS_CACHE_NAME, py_cache)

    return entries


def _find_native_binary(repo_root: Path) -> Path | None:
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    raw_candidates: list[Path] = []
    which_hit = shutil.which(bin_name) or shutil.which("fractalpus-native")
    if which_hit:
        raw_candidates.append(Path(which_hit))
    raw_candidates.append(repo_root / ".ops" / "native" / bin_name)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            raw_candidates.append(Path(local_app) / "Programs" / "Fractalpus" / "bin" / bin_name)
            raw_candidates.append(Path(local_app) / "fractalpus" / "bin" / bin_name)
    else:
        raw_candidates.append(Path.home() / ".local" / "bin" / bin_name)

    existing: list[Path] = []
    seen: set[str] = set()
    for cand in raw_candidates:
        if not cand.is_file():
            continue
        try:
            key = os.path.normcase(os.path.abspath(str(cand)))
        except OSError:
            key = os.path.normcase(str(cand))
        if key not in seen:
            seen.add(key)
            existing.append(cand)

    if not existing:
        return None

    for cand in existing:
        exp_sha, _sums_file, sums_err = _lookup_native_sums_entry(cand)
        if exp_sha is not None or sums_err is not None:
            return cand
    return existing[0]


def audit_split_brain_parity(
    repo_root: Path | str,
    *,
    plugins_dir: Path | str | None = None,
    python_versions: list[dict[str, Any]] | None = None,
    plugin_version: str | None = None,
    native_binary: Path | str | None = None,
    mcp_status: dict[str, Any] | None = None,
    min_mcp_tools: int = _DEFAULT_MIN_UNIFIED_MCP_TOOLS,
    fast_mode: bool = False,
) -> dict[str, Any]:
    """Read-only Full Parity Receipt checking Pythons, plugin, native binary, MCP, SmartScripts, and legacy config."""
    root = Path(repo_root).resolve()
    plug_dir = Path(plugins_dir).resolve() if plugins_dir is not None else None
    repo_ver, _repo_src = _lazy_detect_repo_version(root)
    expected_ver = _norm_semver(repo_ver)

    probe_fn = _resolve_attr("_probe_python_fractalpus_versions", _probe_python_fractalpus_versions)
    if python_versions is not None:
        py_rows = python_versions
    elif probe_fn is _probe_python_fractalpus_versions:
        py_rows = probe_fn(fast_mode=fast_mode)
    else:
        py_rows = probe_fn()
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

    find_native_fn = _resolve_attr("_find_native_binary", _find_native_binary)
    native_path = Path(native_binary) if native_binary is not None else find_native_fn(root)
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
        sha256_fn = _resolve_attr("_sha256_file", _sha256_file)
        lookup_fn = _resolve_attr("_lookup_native_sums_entry", _lookup_native_sums_entry)
        try:
            if sha256_fn is _sha256_file:
                actual_sha = _sha256_file_cached(native_path, use_disk_cache=fast_mode)
            else:
                actual_sha = sha256_fn(native_path).lower()
        except OSError as exc:
            native_info["error"] = f"read_error:{type(exc).__name__}"
        else:
            native_info["sha256_actual"] = actual_sha
            exp_sha, sums_file, sums_err = lookup_fn(native_path)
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
        # Avoid cold-importing mcp_server.tools (190+ modules, including smartscripts
        # and openrouter_client) during fast default doctor runs to prevent importlib
        # lock contention with concurrent doctor checks; read it only when already
        # loaded in sys.modules or when explicitly requested (non-fast mode).
        _loaded_mcp_tools = sys.modules.get("fractalpus.mcp_server.tools")
        if _loaded_mcp_tools is not None or not fast_mode:
            try:
                _mcp_tools = _loaded_mcp_tools
                if _mcp_tools is None:
                    from fractalpus.mcp_server import tools as _mcp_tools  # type: ignore[import-not-found]

                # Count the same stage-filtered tools without importing every organ
                # just to populate the description of the fractalpus_do schema.
                _mcp_tools._ensure_default_tools_registered()
                tools = [{"name": name} for name in _mcp_tools._TOOL_REGISTRY]
                stage = _mcp_tools.get_active_do_stage(root)
                mcp_info["local_registry_tool_count"] = len(_mcp_tools.filter_tools_for_stage(tools, stage))
            except (ImportError, OSError, AttributeError, TypeError, ValueError):
                mcp_info["local_registry_error"] = True

    ss_info = _lazy_inspect_smartscripts_summary(root)
    ops_dir_fn = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    legacy_org_cfg = ops_dir_fn(root) / "ORG_CONFIG.json"
    canary_path = _lazy_resolve_hook_canary_path(root, plug_dir)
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
            remediations.append(f"Install/repair fractalpus on failing interpreter(s): {', '.join(failed_py)}.")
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
        remediations.append(f"Re-sync plugin manifest ({resolved_plugin_ver}) with repo version ({expected_ver}).")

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
            remediations.append(f"Point MCP workspace root (FRACTALPUS_WORKSPACE_ROOT / roots/list) to {root}.")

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
    audit_fn = _resolve_attr("audit_split_brain_parity", audit_split_brain_parity)
    audit_kwargs: dict[str, Any] = {
        "plugins_dir": ctx.get("plugins_dir"),
        "native_binary": ctx.get("native_bin"),
        "mcp_status": ctx.get("mcp_status"),
    }
    is_single = bool(ctx.get("single_check"))
    is_fast = bool(ctx.get("fast_default_run")) and not is_single
    if audit_fn is audit_split_brain_parity:
        audit_kwargs["fast_mode"] = is_fast
    receipt = audit_fn(repo_root, **audit_kwargs)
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


CELL_CHECKS = {"parity.split_brain": _check_parity_split_brain}
