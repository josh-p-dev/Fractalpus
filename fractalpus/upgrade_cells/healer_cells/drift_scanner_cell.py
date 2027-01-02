"""Drift scanner cell for ``dirty_install_healer`` (#9938).

Handles:
- PEP 440 / semver sorting keys and authoritative version / git SHA lookup.
- Site-packages directory discovery with isolated-home safety boundaries.
- Site-packages conflict and pip debris scanning with surviving-code protection.
- Broken wheel, editable shadow, and stale console-script binary detection.
- Stale ``fractalpus mcp serve`` daemon PID discovery with fail-closed ownership matching.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import site
import subprocess
import sysconfig
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.healer_cells import get_facade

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
_SELF_QUERY_RE = re.compile(
    r"\b(?:Get-CimInstance|Get-WmiObject|Win32_Process)\b",
    re.IGNORECASE,
)
_SEMVER_KEY_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(dev|a|alpha|b|beta|rc|c|pre|preview)(\d*))?(.*)$",
    re.IGNORECASE,
)
_EXPLICIT_REPO_ARG_RE = re.compile(
    r"""--repo(?:-root)?(?:=|\s+)(?:"([^"]+)"|'([^']+)'|(\S+))""",
    re.IGNORECASE,
)


def parse_version_key(ver: str) -> Any:
    """Parse a version string into a sortable key preferring ``packaging.version.Version``."""
    text = str(ver or "").strip()
    try:
        from packaging.version import Version

        parsed = Version(text)
        return (1, parsed)
    except (ImportError, ValueError, TypeError):
        parsed = None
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


def is_fractalpus_pyproject(repo_root: Path) -> bool:
    """Return True if ``repo_root/pyproject.toml`` declares ``[project] name = "fractalpus"``."""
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


def read_authoritative_version(repo_root: Path) -> str:
    """Read authoritative Fractalpus version from ``pyproject.toml`` or plugin manifest."""
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        if not is_fractalpus_pyproject(repo_root):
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


def read_git_head_sha(repo_root: Path) -> str:
    """Return ``git rev-parse HEAD`` SHA for ``repo_root`` or empty string."""
    facade = get_facade()
    if not (repo_root / ".git").exists():
        return ""
    try:
        proc = facade.subprocess.run(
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


def is_path_under(child: Path, parent: Path) -> bool:
    """Return True if ``child`` resolves to ``parent`` or inside ``parent``."""
    try:
        child_r = child.resolve()
        parent_r = parent.resolve()
    except OSError:
        return False
    return child_r == parent_r or parent_r in child_r.parents


def normalize_scope_path(raw: Path | str) -> str:
    """Normalize a path string for cross-OS scope comparisons."""
    facade = get_facade()
    os_mod = facade.os
    text = os_mod.path.normcase(os_mod.path.normpath(str(raw))).replace("\\", "/").rstrip("/")
    return text.lower() if os_mod.name == "nt" else text


def discover_site_packages_dirs(
    site_packages_dirs: list[Path | str] | None,
    plugins_dir: Path | str | None = None,
    *,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> list[Path]:
    """Discover unique site-packages directories respecting isolated-home boundaries."""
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
        if plugins_dir is not None and is_path_under(Path(plugins_dir), resolved_home):
            allowed_roots.append(Path(plugins_dir))
        if repo_root is not None and is_path_under(Path(repo_root), resolved_home):
            allowed_roots.append(Path(repo_root))

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        p = Path(raw)
        if (
            isolate_home
            and allowed_roots
            and not any(is_path_under(p, root) for root in allowed_roots)
        ):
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
    except (ImportError, OSError, RuntimeError):
        _ = None

    try:
        paths = sysconfig.get_paths()
        _add(paths.get("purelib"))
        _add(paths.get("platlib"))
    except (OSError, KeyError, RuntimeError):
        _ = None

    try:
        for sp in site.getsitepackages():
            _add(sp)
    except (AttributeError, OSError):
        _ = None

    with contextlib.suppress(AttributeError, OSError):
        _add(site.getusersitepackages())

    return out


def build_ownership_prefixes(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
) -> list[str]:
    """Build normalized ownership scope prefixes for process filtering."""
    prefixes: list[str] = []
    seen: set[str] = set()

    def _add(raw: Path | str | None) -> None:
        if not raw:
            return
        norm = normalize_scope_path(raw)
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


def extract_exe_token(cmdline: str) -> str:
    """Extract the leading executable token from a command line string."""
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


def cmdline_matches_ownership(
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
    del ownership_prefixes
    target_norm = normalize_scope_path(target_repo_root) if target_repo_root is not None else ""
    explicit_repos = list(_EXPLICIT_REPO_ARG_RE.finditer(cmdline))
    if explicit_repos:
        if not target_norm:
            return False
        for m in explicit_repos:
            raw_repo = m.group(1) or m.group(2) or m.group(3) or ""
            if not raw_repo or normalize_scope_path(raw_repo) != target_norm:
                return False
        return True

    if proc_cwd and target_norm and normalize_scope_path(proc_cwd) == target_norm:
        return True

    exe_tok = extract_exe_token(cmdline)
    if exe_tok and interpreter_paths:
        exe_norm = normalize_scope_path(exe_tok)
        allowed_exes = {normalize_scope_path(ip) for ip in interpreter_paths if ip}
        if exe_norm in allowed_exes:
            return True

    return False


def list_stale_mcp_daemon_pids(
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

    facade = get_facade()
    lister = process_lister if process_lister is not None else facade._default_list_mcp_processes
    try:
        raw_procs = lister() or []
    except Exception as exc:  # noqa: BLE001 - injected process_lister may fail with arbitrary errors
        return [], str(exc) or type(exc).__name__

    ownership_prefixes = build_ownership_prefixes(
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
            if not cmdline_matches_ownership(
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
    candidates, _err = list_stale_mcp_daemon_pids(
        process_lister=process_lister,
        activated_utc=activated_utc,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        site_packages_dirs=site_packages_dirs,
    )
    return candidates


def egg_referenced_in_easy_install_pth(sp_dir: Path, egg_entry: Path) -> bool:
    """Return True if ``egg_entry`` is referenced in ``sp_dir/easy-install.pth``."""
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


def has_valid_surviving_dist_metadata(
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


def declared_payload_version(init_file: Path) -> str:
    """Extract ``__version__`` literal from a package ``__init__.py``."""
    try:
        text = init_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"""(?m)^\s*__version__\s*=\s*["']([^"']+)["']""", text)
    return m.group(1).strip() if m else ""


def verify_record_manifest_complete(sp_dir: Path, surviving_entries: list[Path]) -> bool:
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


def has_surviving_importable_code(
    sp_dir: Path,
    surviving_entries: list[Path],
    expected_version: str = "",
) -> bool:
    """Return True if surviving importable ``fractalpus`` code exists in ``sp_dir``."""
    exp_ver = str(expected_version or "").strip()
    pkg_init = sp_dir / "fractalpus" / "__init__.py"
    if pkg_init.is_file():
        # Require positive evidence of a complete target package payload, not just __init__.py.
        if not (sp_dir / "fractalpus" / "cli.py").is_file():
            return False
        if not verify_record_manifest_complete(sp_dir, surviving_entries):
            return False
        declared = declared_payload_version(pkg_init)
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
            if not egg_referenced_in_easy_install_pth(sp_dir, entry):
                continue
            if entry.is_dir():
                egg_init = entry / "fractalpus" / "__init__.py"
                if egg_init.is_file() and (entry / "fractalpus" / "cli.py").is_file():
                    declared = declared_payload_version(egg_init)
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


def surviving_code_targets(sp_dir: Path) -> list[Path]:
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
                    d
                    for d in dirnames
                    if d not in {"worktrees", ".worktrees", ".git", "__pycache__", "node_modules"}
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


def candidate_protects_surviving_code(candidate: Path, protected_targets: list[Path]) -> bool:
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
    facade = get_facade()
    dirs = facade._discover_site_packages_dirs(site_packages_dirs, plugins_dir=plugins_dir)
    pip_debris_re = facade._PIP_DEBRIS_RE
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
            if pip_debris_re.match(name) and entry.is_dir() and not entry.is_symlink():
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

        protected_targets = surviving_code_targets(sp_dir)

        if auth_ver:
            surviving_entries = [entry for entry, ver in matched_dists if ver == auth_ver]
            # NEVER delete the sole installed Fractalpus distribution or any dist
            # unless surviving importable target-version code exists in this site-packages.
            if not surviving_entries or len(matched_dists) <= 1:
                continue
            if not has_surviving_importable_code(sp_dir, surviving_entries, auth_ver):
                continue
            if not has_valid_surviving_dist_metadata(surviving_entries, auth_ver):
                continue
            for entry, ver in matched_dists:
                if ver != auth_ver:
                    if candidate_protects_surviving_code(entry, protected_targets):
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
                key=facade._parse_version_key,
            )
            surviving_entries = [entry for entry, ver in matched_dists if ver == highest_ver]
            if not has_surviving_importable_code(sp_dir, surviving_entries, highest_ver):
                continue
            if not has_valid_surviving_dist_metadata(surviving_entries, highest_ver):
                continue
            for entry, ver in matched_dists:
                if ver != highest_ver:
                    if candidate_protects_surviving_code(entry, protected_targets):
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


def extract_shebang_interpreter(bin_path: Path) -> str | None:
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


def is_valid_dist_info(dist_dir: Path) -> tuple[bool, str]:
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
    facade = get_facade()
    effective_sp = facade._discover_site_packages_dirs(site_packages_dirs, plugins_dir=plugins_dir)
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
                is_valid, reason = is_valid_dist_info(entry)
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

    norm_expected_py = normalize_scope_path(python_executable) if python_executable else ""
    for raw_bin in (bin_dirs or []):
        bin_dir = Path(raw_bin)
        if not bin_dir.is_dir():
            continue
        for fname in ("fractalpus", "fractalpus.exe", "fractalpus-script.py"):
            cand = bin_dir / fname
            if not cand.is_file():
                continue
            shebang = extract_shebang_interpreter(cand)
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
            elif norm_expected_py and normalize_scope_path(shebang) != norm_expected_py:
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


__all__ = [
    "_DIST_EGG_RE",
    "_EXPLICIT_REPO_ARG_RE",
    "_PYPROJECT_NAME_RE",
    "_PYPROJECT_PROJECT_SECTION_RE",
    "_PYPROJECT_VERSION_RE",
    "_SELF_QUERY_RE",
    "_SEMVER_KEY_RE",
    "build_ownership_prefixes",
    "candidate_protects_surviving_code",
    "cmdline_matches_ownership",
    "declared_payload_version",
    "detect_dirty_install_states",
    "discover_site_packages_dirs",
    "egg_referenced_in_easy_install_pth",
    "extract_exe_token",
    "extract_shebang_interpreter",
    "find_stale_mcp_daemon_pids",
    "has_surviving_importable_code",
    "has_valid_surviving_dist_metadata",
    "is_fractalpus_pyproject",
    "is_path_under",
    "is_valid_dist_info",
    "list_stale_mcp_daemon_pids",
    "normalize_scope_path",
    "parse_version_key",
    "read_authoritative_version",
    "read_git_head_sha",
    "scan_site_packages_conflicts",
    "surviving_code_targets",
    "verify_record_manifest_complete",
]
