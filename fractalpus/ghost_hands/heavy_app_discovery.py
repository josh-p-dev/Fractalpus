"""Universal, zero-hardcode heavy-app binary discovery for Ghost Hands (#4877).

Discovers Chrome, Blender, REAPER, and arbitrary registered desktop apps across:
1. Explicit env override (``FRACTALPUS_<APP>_BIN``)
2. ``PATH`` (via ``which_fn``)
3. Repo-local ``.ops/tools/``
4. Windows ``%LOCALAPPDATA%`` (including WinGet packages and WindowsApps)
5. Windows Scoop (``%USERPROFILE%\\scoop\\apps\\<app>\\current\\``)
6. Windows ``ProgramFiles`` & ``ProgramFiles(x86)`` (version-sorted descending)
7. Windows Registry (``winreg`` App Paths + Uninstall InstallLocation/DisplayIcon)
8. macOS ``/Applications``, ``/opt/homebrew/bin``, ``/usr/local/bin``
9. Linux ``/usr/bin``, ``/usr/local/bin``, ``/snap/bin``, and Flatpak exports

Never hardcodes machine-local usernames and strictly verifies ``candidate.is_file()``
so cache directories (e.g. ``%LOCALAPPDATA%\\Blender Foundation\\Blender\\Cache``)
never produce false positives.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

__all__ = [
    "DEFAULT_APP_SPECS",
    "SUPPORTED_HEAVY_APPS",
    "AppDiscoverySpec",
    "DiscoveredAppBinary",
    "auto_discover_installed_apps",
    "build_control_surface_profile",
    "discover_all_heavy_apps",
    "discover_app_binary",
    "is_tkinter_or_stub_binary",
]

SUPPORTED_HEAVY_APPS: tuple[str, ...] = ("chrome", "blender", "reaper")

_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")
_TKINTER_WISH_RE = re.compile(r"^wish(?:\d+(?:\.\d+)?)?$")
_TKINTER_STUB_PATTERNS: tuple[str, ...] = (
    "tk_standin",
    "tkinter_stub",
    "tkinter_standin",
    "fake_app_standin",
    "synthetic_stub",
)


@dataclass(frozen=True)
class AppDiscoverySpec:
    """Extensible discovery specification for a desktop application."""

    app_id: str
    env_var: str
    which_aliases: tuple[str, ...]
    exe_names_win: tuple[str, ...]
    localappdata_subdirs: tuple[str, ...] = ()
    program_files_subdirs: tuple[str, ...] = ()
    scoop_app_names: tuple[str, ...] = ()
    winget_glob_hints: tuple[str, ...] = ()
    registry_app_paths: tuple[str, ...] = ()
    registry_display_names: tuple[str, ...] = ()
    macos_app_paths: tuple[str, ...] = ()
    linux_bin_names: tuple[str, ...] = ()
    flatpak_ids: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ("--version",)


DEFAULT_APP_SPECS: dict[str, AppDiscoverySpec] = {
    "chrome": AppDiscoverySpec(
        app_id="chrome",
        env_var="FRACTALPUS_CHROME_BIN",
        which_aliases=("chrome", "google-chrome", "chromium", "chrome.exe"),
        exe_names_win=("chrome.exe",),
        localappdata_subdirs=(r"Google\Chrome\Application",),
        program_files_subdirs=(r"Google\Chrome\Application",),
        scoop_app_names=("googlechrome", "chrome"),
        winget_glob_hints=("*Chrome*", "*Chromium*"),
        registry_app_paths=("chrome.exe",),
        registry_display_names=("Google Chrome",),
        macos_app_paths=(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ),
        linux_bin_names=("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"),
        flatpak_ids=("com.google.Chrome", "org.chromium.Chromium"),
        version_args=("--version",),
    ),
    "blender": AppDiscoverySpec(
        app_id="blender",
        env_var="FRACTALPUS_BLENDER_BIN",
        which_aliases=("blender", "blender.exe"),
        exe_names_win=("blender.exe",),
        localappdata_subdirs=(
            r"Blender Foundation",
            r"Programs\Blender Foundation",
        ),
        program_files_subdirs=(
            r"Blender Foundation",
            r"Blender",
        ),
        scoop_app_names=("blender",),
        winget_glob_hints=("*Blender*",),
        registry_app_paths=("blender.exe",),
        registry_display_names=("Blender",),
        macos_app_paths=("/Applications/Blender.app/Contents/MacOS/Blender",),
        linux_bin_names=("blender",),
        flatpak_ids=("org.blender.Blender",),
        version_args=("--version",),
    ),
    "reaper": AppDiscoverySpec(
        app_id="reaper",
        env_var="FRACTALPUS_REAPER_BIN",
        which_aliases=("reaper", "reaper.exe"),
        exe_names_win=("reaper.exe",),
        localappdata_subdirs=(
            r"REAPER (x64)",
            r"REAPER",
            r"Programs\REAPER (x64)",
            r"Programs\REAPER",
        ),
        program_files_subdirs=(
            r"REAPER (x64)",
            r"REAPER",
        ),
        scoop_app_names=("reaper",),
        winget_glob_hints=("*REAPER*", "*Cockos*"),
        registry_app_paths=("reaper.exe",),
        registry_display_names=("REAPER",),
        macos_app_paths=(
            "/Applications/REAPER.app/Contents/MacOS/REAPER",
            "/Applications/REAPER64.app/Contents/MacOS/REAPER",
        ),
        linux_bin_names=("reaper",),
        flatpak_ids=(),
        version_args=("-version",),
    ),
}


@dataclass(frozen=True)
class DiscoveredAppBinary:
    """Structured discovery result for a desktop application binary."""

    app_id: str
    installed: bool
    binary_path: str | None
    discovery_source: str
    version: str | None
    searched_roots_count: int
    status: str  # "INSTALLED" | "MISSING_BINARY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "installed": bool(self.installed),
            "binary_path": self.binary_path,
            "discovery_source": self.discovery_source,
            "version": self.version,
            "searched_roots_count": int(self.searched_roots_count),
            "status": self.status,
        }


def _default_spec_for(app_id: str) -> AppDiscoverySpec:
    normalized = app_id.strip().lower()
    if normalized in DEFAULT_APP_SPECS:
        return DEFAULT_APP_SPECS[normalized]
    env_key = f"FRACTALPUS_{re.sub(r'[^A-Z0-9]+', '_', normalized.upper())}_BIN"
    return AppDiscoverySpec(
        app_id=normalized,
        env_var=env_key,
        which_aliases=(normalized, f"{normalized}.exe"),
        exe_names_win=(f"{normalized}.exe",),
        localappdata_subdirs=(normalized, os.path.join("Programs", normalized)),
        program_files_subdirs=(normalized,),
        scoop_app_names=(normalized,),
        winget_glob_hints=(f"*{normalized}*",),
        registry_app_paths=(f"{normalized}.exe",),
        registry_display_names=(normalized,),
        macos_app_paths=(f"/Applications/{normalized}.app/Contents/MacOS/{normalized}",),
        linux_bin_names=(normalized,),
    )


def _version_sort_key(path: Path) -> tuple[tuple[int, ...], str]:
    """Numeric version tuple sort key so Blender 5.3 > Blender 4.2 > Blender 4.10."""
    match = _VERSION_RE.search(path.name)
    if match:
        parts = tuple(int(p) for p in match.group(1).split("."))
        return (parts, path.name.lower())
    return ((), path.name.lower())


def _extract_version_from_path(binary_path: Path) -> str | None:
    for part in (binary_path.parent.name, binary_path.parent.parent.name, binary_path.name):
        match = _VERSION_RE.search(part)
        if match:
            return match.group(1)
    return None


def _probe_binary_version(binary_path: Path, version_args: tuple[str, ...]) -> str | None:
    if not version_args:
        return None
    try:
        proc = subprocess.run(
            [str(binary_path), *version_args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    match = _VERSION_RE.search(output)
    return match.group(1) if match else None


def _resolve_version(
    binary_path: Path,
    spec: AppDiscoverySpec,
    *,
    probe_version: bool,
) -> str | None:
    version = _extract_version_from_path(binary_path)
    if version is None and probe_version:
        version = _probe_binary_version(binary_path, spec.version_args)
    return version


def is_tkinter_or_stub_binary(candidate: Path | str | None) -> bool:
    """Return True if candidate matches Tkinter/wish or synthetic stand-in patterns."""
    if not candidate:
        return False
    try:
        path = Path(candidate)
    except (TypeError, ValueError):
        return False
    stem = path.stem.strip().lower()
    name = path.name.strip().lower()
    if _TKINTER_WISH_RE.match(stem):
        return True
    return any(pattern in stem or pattern in name for pattern in _TKINTER_STUB_PATTERNS)


def _is_valid_binary(candidate: Path | str | None) -> Path | None:
    if not candidate:
        return None
    try:
        path = Path(candidate).expanduser()
        if is_tkinter_or_stub_binary(path):
            return None
        if path.is_file():
            return path.resolve()
    except OSError:
        return None
    return None


def _safe_subdirs_desc(root: Path) -> list[Path]:
    try:
        if not root.is_dir():
            return []
        children = [child for child in root.iterdir() if child.is_dir()]
    except OSError:
        return []
    return sorted(children, key=_version_sort_key, reverse=True)


def _find_in_dir_tree(root: Path, exe_names: tuple[str, ...], *, max_depth: int = 2) -> Path | None:
    if not root.is_dir():
        return None
    for exe in exe_names:
        hit = _is_valid_binary(root / exe)
        if hit is not None:
            return hit
    if max_depth <= 0:
        return None
    for child in _safe_subdirs_desc(root):
        hit = _find_in_dir_tree(child, exe_names, max_depth=max_depth - 1)
        if hit is not None:
            return hit
    return None


def _clean_registry_exe(raw_value: str) -> str:
    value = raw_value.strip()
    if value.startswith('"'):
        end = value.find('"', 1)
        if end > 1:
            return value[1:end]
    if "," in value:
        value = value.split(",", 1)[0].strip()
    return value


def _search_windows_registry(spec: AppDiscoverySpec) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)

    # 1. App Paths
    for app_exe in spec.registry_app_paths:
        subkey_path = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{app_exe}"
        for hive in hives:
            try:
                with winreg.OpenKey(hive, subkey_path) as key:
                    val, _ = winreg.QueryValueEx(key, None)
                    if isinstance(val, str):
                        hit = _is_valid_binary(_clean_registry_exe(val))
                        if hit is not None:
                            return hit
            except OSError:
                continue

    # 2. Uninstall keys (InstallLocation / DisplayIcon)
    uninstall_paths = (
        r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    wanted = tuple(n.lower() for n in spec.registry_display_names if n)
    if not wanted:
        return None

    for hive in hives:
        for uninstall_path in uninstall_paths:
            try:
                with winreg.OpenKey(hive, uninstall_path) as root_key:
                    subkey_count = winreg.QueryInfoKey(root_key)[0]
                    for idx in range(subkey_count):
                        try:
                            name = winreg.EnumKey(root_key, idx)
                            with winreg.OpenKey(root_key, name) as item_key:
                                display_name = ""
                                try:
                                    dn, _ = winreg.QueryValueEx(item_key, "DisplayName")
                                    if isinstance(dn, str):
                                        display_name = dn.lower()
                                except OSError:
                                    continue
                                if not any(w in display_name for w in wanted):
                                    continue
                                try:
                                    install_loc, _ = winreg.QueryValueEx(item_key, "InstallLocation")
                                    if isinstance(install_loc, str) and install_loc.strip():
                                        hit = _find_in_dir_tree(
                                            Path(install_loc.strip()),
                                            spec.exe_names_win,
                                            max_depth=1,
                                        )
                                        if hit is not None:
                                            return hit
                                except OSError:
                                    pass
                                try:
                                    display_icon, _ = winreg.QueryValueEx(item_key, "DisplayIcon")
                                    if isinstance(display_icon, str) and display_icon.strip():
                                        hit = _is_valid_binary(_clean_registry_exe(display_icon))
                                        if hit is not None:
                                            return hit
                                except OSError:
                                    pass
                        except OSError:
                            continue
            except OSError:
                continue
    return None


def _build_result(
    spec: AppDiscoverySpec,
    binary_path: Path | None,
    source: str,
    searched_roots_count: int,
    *,
    probe_version: bool,
) -> DiscoveredAppBinary:
    if binary_path is None:
        return DiscoveredAppBinary(
            app_id=spec.app_id,
            installed=False,
            binary_path=None,
            discovery_source="missing",
            version=None,
            searched_roots_count=searched_roots_count,
            status="MISSING_BINARY",
        )
    return DiscoveredAppBinary(
        app_id=spec.app_id,
        installed=True,
        binary_path=str(binary_path),
        discovery_source=source,
        version=_resolve_version(binary_path, spec, probe_version=probe_version),
        searched_roots_count=searched_roots_count,
        status="INSTALLED",
    )


def discover_app_binary(
    app_id: str,
    *,
    spec: AppDiscoverySpec | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    probe_version: bool = False,
) -> DiscoveredAppBinary:
    """Discover a single heavy desktop app binary with zero false positives."""
    eff_spec = spec or _default_spec_for(app_id)
    eff_platform = platform if platform is not None else sys.platform
    eff_env = os.environ if env is None else env
    searched_roots_count = 0

    # 1. Explicit env override (FRACTALPUS_<APP>_BIN)
    env_override = eff_env.get(eff_spec.env_var, "").strip()
    if env_override:
        searched_roots_count += 1
        hit = _is_valid_binary(env_override)
        if hit is not None:
            return _build_result(
                eff_spec, hit, "env_override", searched_roots_count, probe_version=probe_version
            )

    # 2. PATH (which_fn)
    searched_roots_count += 1
    for alias in eff_spec.which_aliases:
        try:
            raw_hit = which_fn(alias)
        except OSError:
            raw_hit = None
        hit = _is_valid_binary(raw_hit)
        if hit is not None:
            return _build_result(
                eff_spec, hit, "path", searched_roots_count, probe_version=probe_version
            )

    # 3. Repo-local .ops/tools/
    eff_repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
    ops_tools = eff_repo_root / ".ops" / "tools"
    searched_roots_count += 1
    if ops_tools.is_dir():
        exe_names = eff_spec.exe_names_win if eff_platform == "win32" else eff_spec.linux_bin_names
        hit = _find_in_dir_tree(ops_tools, exe_names or eff_spec.which_aliases, max_depth=2)
        if hit is not None:
            return _build_result(
                eff_spec, hit, "ops_tools", searched_roots_count, probe_version=probe_version
            )

    if eff_platform == "win32":
        local_app_raw = eff_env.get("LOCALAPPDATA", "").strip()
        if local_app_raw:
            local_app = Path(local_app_raw)
            # 4a. %LOCALAPPDATA% app directories
            for sub in eff_spec.localappdata_subdirs:
                root = local_app / sub
                searched_roots_count += 1
                hit = _find_in_dir_tree(root, eff_spec.exe_names_win, max_depth=2)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "localappdata", searched_roots_count, probe_version=probe_version
                    )

            # 4b. %LOCALAPPDATA%\Microsoft\WinGet\Packages\*
            winget_root = local_app / "Microsoft" / "WinGet" / "Packages"
            searched_roots_count += 1
            if winget_root.is_dir():
                for pattern in eff_spec.winget_glob_hints:
                    try:
                        matches = sorted(
                            (p for p in winget_root.glob(pattern) if p.is_dir()),
                            key=_version_sort_key,
                            reverse=True,
                        )
                    except OSError:
                        matches = []
                    for pkg_dir in matches:
                        hit = _find_in_dir_tree(pkg_dir, eff_spec.exe_names_win, max_depth=3)
                        if hit is not None:
                            return _build_result(
                                eff_spec, hit, "winget", searched_roots_count, probe_version=probe_version
                            )

            # 4c. %LOCALAPPDATA%\Microsoft\WindowsApps
            winapps_root = local_app / "Microsoft" / "WindowsApps"
            searched_roots_count += 1
            hit = _find_in_dir_tree(winapps_root, eff_spec.exe_names_win, max_depth=0)
            if hit is not None:
                return _build_result(
                    eff_spec, hit, "localappdata", searched_roots_count, probe_version=probe_version
                )

        # 5. %USERPROFILE%\scoop\apps\<app>\current\
        user_profile_raw = eff_env.get("USERPROFILE", "").strip()
        if user_profile_raw:
            scoop_apps = Path(user_profile_raw) / "scoop" / "apps"
            for scoop_name in eff_spec.scoop_app_names:
                scoop_current = scoop_apps / scoop_name / "current"
                searched_roots_count += 1
                hit = _find_in_dir_tree(scoop_current, eff_spec.exe_names_win, max_depth=1)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "scoop", searched_roots_count, probe_version=probe_version
                    )

        # 6. ProgramFiles & ProgramFiles(x86) (version-sorted descending)
        pf_roots: list[Path] = []
        for pf_key in ("ProgramFiles", "ProgramFiles(x86)"):
            pf_val = eff_env.get(pf_key, "").strip()
            if pf_val:
                pf_roots.append(Path(pf_val))
        for pf_root in pf_roots:
            for sub in eff_spec.program_files_subdirs:
                root = pf_root / sub
                searched_roots_count += 1
                hit = _find_in_dir_tree(root, eff_spec.exe_names_win, max_depth=2)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "program_files", searched_roots_count, probe_version=probe_version
                    )

        # 7. Windows Registry (App Paths + Uninstall InstallLocation/DisplayIcon)
        searched_roots_count += 1
        reg_hit = _search_windows_registry(eff_spec)
        if reg_hit is not None:
            return _build_result(
                eff_spec, reg_hit, "registry", searched_roots_count, probe_version=probe_version
            )

    elif eff_platform == "darwin":
        for mac_path in eff_spec.macos_app_paths:
            searched_roots_count += 1
            hit = _is_valid_binary(mac_path)
            if hit is not None:
                return _build_result(
                    eff_spec, hit, "macos_app", searched_roots_count, probe_version=probe_version
                )
        for brew_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
            root = Path(brew_dir)
            searched_roots_count += 1
            for alias in eff_spec.which_aliases:
                hit = _is_valid_binary(root / alias)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "macos_app", searched_roots_count, probe_version=probe_version
                    )

    else:
        for sys_dir in ("/usr/bin", "/usr/local/bin", "/snap/bin"):
            root = Path(sys_dir)
            searched_roots_count += 1
            for bin_name in eff_spec.linux_bin_names or eff_spec.which_aliases:
                hit = _is_valid_binary(root / bin_name)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "linux_system", searched_roots_count, probe_version=probe_version
                    )
        for flatpak_dir in (
            "/var/lib/flatpak/exports/bin",
            str(Path.home() / ".local/share/flatpak/exports/bin"),
        ):
            root = Path(flatpak_dir)
            searched_roots_count += 1
            for fid in eff_spec.flatpak_ids:
                hit = _is_valid_binary(root / fid)
                if hit is not None:
                    return _build_result(
                        eff_spec, hit, "linux_system", searched_roots_count, probe_version=probe_version
                    )

    return _build_result(
        eff_spec, None, "missing", searched_roots_count, probe_version=probe_version
    )


def discover_all_heavy_apps(
    apps: Sequence[str] = SUPPORTED_HEAVY_APPS,
    *,
    extra_specs: Mapping[str, AppDiscoverySpec] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    probe_version: bool = False,
) -> dict[str, DiscoveredAppBinary]:
    """Discover all requested desktop applications and return a mapping by app_id."""
    results: dict[str, DiscoveredAppBinary] = {}
    for raw_app in apps:
        app_id = raw_app.strip().lower()
        spec = None
        if extra_specs is not None:
            spec = extra_specs.get(app_id) or extra_specs.get(raw_app)
        results[app_id] = discover_app_binary(
            app_id,
            spec=spec,
            repo_root=repo_root,
            platform=platform,
            env=env,
            which_fn=which_fn,
            probe_version=probe_version,
        )
    return results


def _iter_discovered_binaries(root: Path, *, eff_platform: str) -> list[Path]:
    """Scan a directory tree for arbitrary executables without invented caps."""
    discovered: list[Path] = []
    if not root.is_dir():
        return discovered

    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        if eff_platform != "win32":
            # Handle macOS/POSIX .app bundles before descending into them.
            remaining_dirs: list[str] = []
            for dname in dirnames:
                if dname.lower().endswith(".app"):
                    macos_dir = current / dname / "Contents" / "MacOS"
                    if macos_dir.is_dir():
                        try:
                            for entry in macos_dir.iterdir():
                                hit = _is_valid_binary(entry)
                                if hit is not None and os.access(hit, os.X_OK):
                                    discovered.append(hit)
                        except OSError:
                            pass
                else:
                    remaining_dirs.append(dname)
            dirnames[:] = remaining_dirs

        for fname in filenames:
            candidate = current / fname
            if eff_platform == "win32":
                if candidate.suffix.lower() != ".exe":
                    continue
                hit = _is_valid_binary(candidate)
                if hit is not None:
                    discovered.append(hit)
            else:
                hit = _is_valid_binary(candidate)
                if hit is not None and os.access(hit, os.X_OK):
                    discovered.append(hit)

    return discovered


def auto_discover_installed_apps(
    *,
    extra_roots: Sequence[str | os.PathLike[str]] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    probe_version: bool = False,
    include_defaults: bool = True,
) -> dict[str, DiscoveredAppBinary]:
    """Auto-discover installed apps across defaults, .ops/tools, and arbitrary roots."""
    eff_platform = platform if platform is not None else sys.platform
    results: dict[str, DiscoveredAppBinary] = (
        discover_all_heavy_apps(
            repo_root=repo_root,
            platform=eff_platform,
            env=env,
            which_fn=which_fn,
            probe_version=probe_version,
        )
        if include_defaults
        else {}
    )

    scan_roots: list[Path] = []
    eff_repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
    scan_roots.append(eff_repo_root / ".ops" / "tools")
    if extra_roots is not None:
        for raw_root in extra_roots:
            scan_roots.append(Path(raw_root).expanduser())

    searched_roots_count = 0
    for root in scan_roots:
        searched_roots_count += 1
        for hit in _iter_discovered_binaries(root, eff_platform=eff_platform):
            if is_tkinter_or_stub_binary(hit):
                continue
            app_id = hit.stem.strip().lower()
            if not app_id:
                continue
            existing = results.get(app_id)
            if existing is not None and existing.installed:
                continue
            results[app_id] = DiscoveredAppBinary(
                app_id=app_id,
                installed=True,
                binary_path=str(hit),
                discovery_source="auto_discovered",
                version=_extract_version_from_path(hit),
                searched_roots_count=searched_roots_count,
                status="INSTALLED",
            )

    return results


def build_control_surface_profile(
    discovered: DiscoveredAppBinary,
    *,
    window_meta: Mapping[str, Any] | None = None,
    vision_grounder: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Build a Canon Law 1 control surface profile for a discovered application."""
    from fractalpus.ghost_hands.universal_apps import adapt_control_surface

    meta: dict[str, Any] = dict(window_meta) if window_meta is not None else {}
    meta.setdefault("executable_path", discovered.binary_path or "")
    meta.setdefault("process_name", discovered.app_id)

    adaptation = adapt_control_surface(meta, vision_grounder=vision_grounder)
    adaptation_dict = adaptation.to_dict()
    rejected = bool(getattr(adaptation, "rejected", adaptation_dict.get("rejected", False)))
    rejection_reason = getattr(
        adaptation,
        "rejection_reason",
        adaptation_dict.get("rejection_reason"),
    )
    hardware_input_only = bool(
        getattr(
            adaptation,
            "hardware_input_only",
            adaptation_dict.get("hardware_input_only", True),
        )
    )
    hardcoded_coordinate_tables = bool(
        getattr(
            adaptation,
            "hardcoded_coordinate_tables",
            adaptation_dict.get("hardcoded_coordinate_tables", False),
        )
    )
    canon_law_1_verified = bool(
        getattr(
            adaptation,
            "canon_law_1_verified",
            adaptation_dict.get(
                "canon_law_1_verified",
                (not rejected) and hardware_input_only and (not hardcoded_coordinate_tables),
            ),
        )
    )

    return {
        "app_id": discovered.app_id,
        "installed": bool(discovered.installed),
        "binary_path": discovered.binary_path,
        "vision_model": MODEL_SLUG_JEV_1_16_0,
        "canon_law_1_verified": canon_law_1_verified,
        "hardware_input_only": hardware_input_only,
        "hardcoded_coordinate_tables": hardcoded_coordinate_tables,
        "rejected": rejected,
        "rejection_reason": rejection_reason,
        "adaptation": adaptation_dict,
    }
