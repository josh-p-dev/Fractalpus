"""Universal desktop application, GPU, and audio plugin discovery registry.

Provides fast, bounded-depth discovery across standard OS install trees with
optional Blood S0 native classification dispatch and fail-closed Python parity
fallback.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

ALLOWED_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_double_click",
        "mouse_drag",
        "mouse_scroll",
        "keyboard_type",
        "keyboard_shortcut",
        "keyboard_press",
    }
)

BANNED_HOLLOWING_CHANNELS: frozenset[str] = frozenset(
    {
        "bpy",
        "dcc_background_python",
        "wm_settext",
        "cdp_runtime_evaluate",
        "daw_renderproject",
        "fluidsynth_cli",
        "osc_bypass",
        "rpc_bypass",
    }
)

_BANNED_CHANNEL_SUBSTRINGS: tuple[str, ...] = (
    "bpy",
    "wm_settext",
    "runtime.evaluate",
    "renderproject",
)

_TK_CLASS_TOKENS: frozenset[str] = frozenset(
    {"tk", "tktoplevel", "tkchild", "tkinter"}
)

_TK_PROCESS_NAMES: frozenset[str] = frozenset(
    {"wish", "wish86", "tk_standin", "tkinter_stub"}
)

_TK_TITLE_MARKERS: tuple[str, ...] = (
    "tkinter stand-in",
    "synthetic stub",
)

SKIP_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".git",
        "winsxs",
        "__pycache__",
        "cache",
        "caches",
        "code cache",
        "gpucache",
        "crashpad",
        "logs",
        "temp",
        "tmp",
        "$recycle.bin",
        "system volume information",
        "site-packages",
        "dist-packages",
        ".venv",
        "venv",
        "driverstore",
        "installer",
        "windowsapps",
    }
)

AUDIO_PLUGIN_EXTENSIONS: dict[str, str] = {
    ".vst3": "vst3",
    ".clap": "clap",
    ".sfz": "sfz",
    ".sf2": "sf2",
}

NATIVE_BIN_ENV = "FRACTALPUS_UNIVERSAL_APPS_S0_BIN"
TOOLS_ROOT_ENV = "FRACTALPUS_TOOLS_ROOT"
NATIVE_BIN_NAME = (
    "universal_apps_s0.exe" if os.name == "nt" else "universal_apps_s0"
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Keyword -> (domain, channels) rules ordered from most specific to general.
_DOMAIN_RULES: tuple[tuple[tuple[str, ...], str, tuple[str, ...]], ...] = (
    (
        (
            "unreal",
            "unity",
            "godot",
            "maya",
            "houdini",
            "cinema 4d",
            "c4d",
            "3dsmax",
            "zbrush",
            "substance",
            "freecad",
        ),
        "3d_render",
        ("uia", "isolated_hdesk", "wgc_dxgi_vision", "cli_scripting", "python_api"),
    ),
    (
        (
            "ableton",
            "fl64",
            "fl studio",
            "cubase",
            "logic pro",
            "bitwig",
            "studio one",
            "pro tools",
            "ardour",
            "waveform",
            "renoise",
            "reason",
            "surge",
            "vital",
            "kontakt",
            "fluidsynth",
        ),
        "daw_audio",
        ("uia", "isolated_hdesk", "wgc_dxgi_vision", "cli_scripting", "osc", "ipc"),
    ),
    (
        (
            "chrome",
            "chromium",
            "msedge",
            "edge",
            "firefox",
            "brave",
            "opera",
            "vivaldi",
            "safari",
            "arc",
        ),
        "browser_cdp",
        ("cdp", "uia", "isolated_hdesk", "wgc_dxgi_vision"),
    ),
    (
        (
            "ffmpeg",
            "ffprobe",
            "ffplay",
            "obs64",
            "obs",
            "vlc",
            "handbrake",
            "mkvmerge",
            "mpv",
            "resolve",
            "davinci",
            "premiere",
            "afterfx",
            "after effects",
            "kdenlive",
            "shotcut",
        ),
        "media_mux",
        ("cli_scripting", "uia", "isolated_hdesk", "wgc_dxgi_vision", "ipc"),
    ),
    (
        (
            "code",
            "vscode",
            "cursor",
            "windsurf",
            "antigravity",
            "pycharm",
            "idea",
            "webstorm",
            "clion",
            "goland",
            "rider",
            "neovim",
            "nvim",
            "vim",
            "sublime",
            "zed",
            "androidstudio",
            "devenv",
        ),
        "ide_code",
        ("uia", "isolated_hdesk", "cli_scripting", "ipc"),
    ),
    (
        (
            "illustrator",
            "inkscape",
            "krita",
            "figma",
            "affinity",
            "paint.net",
            "aseprite",
            "canva",
            "lightroom",
            "indesign",
        ),
        "creative_gui",
        ("uia", "isolated_hdesk", "wgc_dxgi_vision", "ipc"),
    ),
)


@dataclass(slots=True)
class DiscoveredApp:
    """Metadata and control channels for a discovered desktop application."""

    app_id: str
    display_name: str
    executable_path: str
    domain: str
    channels: list[str]
    version: str = ""
    source: str = ""
    confidence: float = 0.9
    classifier: str = "python_fallback"


@dataclass(slots=True)
class GpuDevice:
    """Metadata for a detected GPU adapter."""

    name: str
    vendor: str
    vram_mb: int | None = None
    driver_version: str = ""
    source: str = ""


@dataclass(slots=True)
class AudioPlugin:
    """Metadata for a detected audio plugin or soundbank."""

    name: str
    format: str
    path: str


@dataclass(slots=True)
class DiscoveryReceipt:
    """Complete result receipt from a universal app discovery scan."""

    apps: list[DiscoveredApp] = field(default_factory=list)
    gpus: list[GpuDevice] = field(default_factory=list)
    audio_plugins: list[AudioPlugin] = field(default_factory=list)
    elapsed_ms: float = 0.0
    used_native: bool = False
    binary_sha256: str | None = None
    fallback_reason: str | None = None
    platform_os: str = ""
    scanned_roots: list[str] = field(default_factory=list)
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return dataclasses.asdict(self)


def _make_app_id(name: str, path: Path) -> str:
    stem = _NON_ALNUM_RE.sub("-", name.lower()).strip("-")
    if not stem:
        stem = _NON_ALNUM_RE.sub("-", path.stem.lower()).strip("-") or "app"
    digest = hashlib.sha256(str(path).lower().encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{stem}-{digest}"


def _display_name_from_path(path: Path) -> str:
    stem = path.stem.replace("_", " ").replace("-", " ").strip()
    return stem.title() if stem else path.name


def classify_executable(path: str | Path) -> DiscoveredApp:
    """Classify an executable path into a domain and supported control channels."""
    exe_path = Path(path)
    haystack = f"{exe_path.stem} {exe_path.parent.name} {exe_path}".lower()
    display_name = _display_name_from_path(exe_path)

    for keywords, domain, channels in _DOMAIN_RULES:
        if any(kw in haystack for kw in keywords):
            return DiscoveredApp(
                app_id=_make_app_id(display_name, exe_path),
                display_name=display_name,
                executable_path=str(exe_path),
                domain=domain,
                channels=list(channels),
                source="classifier",
                confidence=0.9,
                classifier="python_fallback",
            )

    return DiscoveredApp(
        app_id=_make_app_id(display_name, exe_path),
        display_name=display_name,
        executable_path=str(exe_path),
        domain="system_tool",
        channels=["cli_scripting", "uia", "isolated_hdesk"],
        source="classifier",
        confidence=0.6,
        classifier="python_fallback",
    )


def _portable_tools_roots(workspace_root: str | Path | None = None) -> list[Path]:
    """Resolve portable `.ops/tools` directories without hardcoded usernames."""
    candidates: list[Path] = []
    env_tools = os.environ.get(TOOLS_ROOT_ENV)
    if env_tools:
        candidates.append(Path(env_tools))
    if workspace_root is not None:
        candidates.append(Path(workspace_root) / ".ops" / "tools")
    repo_root = Path(__file__).resolve().parents[2]
    candidates.append(repo_root / ".ops" / "tools")
    candidates.append(Path.cwd() / ".ops" / "tools")

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in candidates:
        key = str(root).lower()
        if key not in seen and root.exists():
            seen.add(key)
            deduped.append(root)
    return deduped


def _default_app_roots(
    *, workspace_root: str | Path | None = None, extra_roots: Sequence[str | Path] | None = None
) -> list[Path]:
    roots: list[Path] = []
    roots.extend(_portable_tools_roots(workspace_root))
    if extra_roots:
        roots.extend(Path(r) for r in extra_roots)
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            val = os.environ.get(env_key)
            if val:
                roots.append(Path(val))
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            lad = Path(local_app_data)
            roots.append(lad / "Programs")
            roots.append(lad / "Microsoft" / "WinGet" / "Packages")
    else:
        roots.extend([Path("/Applications"), Path("/usr/bin"), Path("/usr/local/bin")])

    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if entry:
            roots.append(Path(entry))

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root).lower()
        if key not in seen and root.exists():
            seen.add(key)
            deduped.append(root)
    return deduped


def _default_audio_plugin_roots(*, workspace_root: str | Path | None = None) -> list[Path]:
    roots: list[Path] = []
    for tools_root in _portable_tools_roots(workspace_root):
        roots.append(tools_root / "soundfonts")
    if os.name == "nt":
        common_files = os.environ.get("CommonProgramFiles")
        if common_files:
            cf = Path(common_files)
            roots.append(cf / "VST3")
            roots.append(cf / "CLAP")
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            lad = Path(local_app_data)
            roots.append(lad / "Programs" / "Common" / "VST3")
            roots.append(lad / "Programs" / "Common" / "CLAP")
            roots.append(lad / "SFZ")
            roots.append(lad / "SF2")
        program_data = os.environ.get("ProgramData")
        if program_data:
            pd = Path(program_data)
            roots.append(pd / "VST3")
            roots.append(pd / "CLAP")
            roots.append(pd / "SFZ")
            roots.append(pd / "SF2")
    else:
        home = Path.home()
        roots.extend(
            [
                Path("/Library/Audio/Plug-Ins/VST3"),
                Path("/Library/Audio/Plug-Ins/CLAP"),
                home / ".vst3",
                home / ".clap",
                Path("/usr/lib/vst3"),
                Path("/usr/lib/clap"),
                Path("/usr/share/sounds/sf2"),
                Path("/usr/share/sounds/sfz"),
            ]
        )

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root).lower()
        if key not in seen and root.exists():
            seen.add(key)
            deduped.append(root)
    return deduped


def _iter_executables(root: Path, max_depth: int, max_items: int | None) -> Iterable[Path]:
    """Bounded-depth BFS directory scan yielding executable candidates."""
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    yielded = 0
    is_windows = os.name == "nt"

    while queue and (max_items is None or yielded < max_items):
        current, depth = queue.popleft()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name_lower = entry.name.lower()
                    if entry.is_dir(follow_symlinks=False):
                        if not is_windows and name_lower.endswith(".app"):
                            yield Path(entry.path)
                            yielded += 1
                            if max_items is not None and yielded >= max_items:
                                return
                            continue
                        if depth < max_depth and name_lower not in SKIP_DIRS:
                            queue.append((Path(entry.path), depth + 1))
                    elif entry.is_file(follow_symlinks=False):
                        if is_windows:
                            if name_lower.endswith(".exe"):
                                yield Path(entry.path)
                                yielded += 1
                                if max_items is not None and yielded >= max_items:
                                    return
                        else:
                            if os.access(entry.path, os.X_OK):
                                yield Path(entry.path)
                                yielded += 1
                                if max_items is not None and yielded >= max_items:
                                    return
        except OSError:
            continue


def _infer_vendor(name: str) -> str:
    lower = name.lower()
    if "nvidia" in lower or "geforce" in lower or "rtx" in lower or "quadro" in lower:
        return "NVIDIA"
    if "amd" in lower or "radeon" in lower:
        return "AMD"
    if "intel" in lower or "arc " in lower or "iris" in lower or "uhd" in lower:
        return "Intel"
    if "apple" in lower:
        return "Apple"
    return "Unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class UniversalAppRegistry:
    """Registry for discovering desktop apps, GPUs, and audio plugins."""

    def __init__(
        self,
        *,
        app_roots: Sequence[str | Path] | None = None,
        audio_plugin_roots: Sequence[str | Path] | None = None,
        workspace_root: str | Path | None = None,
        extra_roots: Sequence[str | Path] | None = None,
        max_depth: int = 3,
        max_candidates_per_root: int | None = None,
        native_bin_path: str | Path | None = None,
    ) -> None:
        self.app_roots = (
            [Path(r) for r in app_roots]
            if app_roots is not None
            else _default_app_roots(workspace_root=workspace_root, extra_roots=extra_roots)
        )
        self.audio_plugin_roots = (
            [Path(r) for r in audio_plugin_roots]
            if audio_plugin_roots is not None
            else _default_audio_plugin_roots(workspace_root=workspace_root)
        )
        self.max_depth = max_depth
        self.max_candidates_per_root = max_candidates_per_root
        self._native_bin_override = Path(native_bin_path) if native_bin_path is not None else None

    def _resolve_native_binary(self) -> Path | None:
        if self._native_bin_override is not None:
            return self._native_bin_override if self._native_bin_override.is_file() else None
        env_bin = os.environ.get(NATIVE_BIN_ENV)
        if env_bin:
            p = Path(env_bin)
            if p.is_file():
                return p
        repo_root = Path(__file__).resolve().parents[2]
        candidate = (
            repo_root
            / "native"
            / "universal_apps_s0"
            / "target"
            / "release"
            / NATIVE_BIN_NAME
        )
        return candidate if candidate.is_file() else None

    def _run_native_classifier(
        self, binary: Path, candidates: list[str]
    ) -> tuple[list[DiscoveredApp] | None, str | None, str | None]:
        try:
            sha256 = _sha256_file(binary)
            proc = subprocess.run(
                [str(binary)],
                input="\n".join(candidates),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
            )
            if proc.returncode != 0:
                reason = proc.stderr.strip() or f"native exit code {proc.returncode}"
                return None, None, reason
            payload = json.loads(proc.stdout)
            raw_apps = payload.get("apps", payload) if isinstance(payload, dict) else payload
            if not isinstance(raw_apps, list):
                return None, None, "native output did not contain an apps list"
            apps: list[DiscoveredApp] = []
            for item in raw_apps:
                if not isinstance(item, dict):
                    continue
                apps.append(
                    DiscoveredApp(
                        app_id=str(item.get("app_id", "")),
                        display_name=str(item.get("display_name", "")),
                        executable_path=str(item.get("executable_path", "")),
                        domain=str(item.get("domain", "system_tool")),
                        channels=list(item.get("channels", [])),
                        version=str(item.get("version", "")),
                        source=str(item.get("source", "native_s0")),
                        confidence=float(item.get("confidence", 0.95)),
                        classifier="native_s0",
                    )
                )
            return apps, sha256, None
        except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError, TypeError) as exc:
            return None, None, f"native dispatch failed: {exc}"

    def discover_gpus(self) -> list[GpuDevice]:
        """Detect GPUs via nvidia-smi with an optional WMI/PowerShell fallback on Windows."""
        gpus: list[GpuDevice] = []
        nvidia_cmds: list[str] = []
        which_nvidia = shutil.which("nvidia-smi")
        if which_nvidia:
            nvidia_cmds.append(which_nvidia)
        if os.name == "nt":
            win_nvidia = (
                Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
            )
            if win_nvidia.is_file() and str(win_nvidia) not in nvidia_cmds:
                nvidia_cmds.append(str(win_nvidia))
            pf_nvidia = (
                Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                / "NVIDIA Corporation"
                / "NVSMI"
                / "nvidia-smi.exe"
            )
            if pf_nvidia.is_file() and str(pf_nvidia) not in nvidia_cmds:
                nvidia_cmds.append(str(pf_nvidia))

        for nvidia_cmd in nvidia_cmds:
            try:
                proc = subprocess.run(
                    [
                        nvidia_cmd,
                        "--query-gpu=name,memory.total,driver_version",
                        "--format=csv,noheader,nounits",
                    ],
                    text=True,
                    capture_output=True,
                    timeout=3,
                    check=False,
                    creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    for line in proc.stdout.strip().splitlines():
                        parts = [p.strip() for p in line.split(",")]
                        if len(parts) >= 3:
                            try:
                                vram_mb = int(float(parts[1]))
                            except ValueError:
                                vram_mb = None
                            gpus.append(
                                GpuDevice(
                                    name=parts[0],
                                    vendor="NVIDIA",
                                    vram_mb=vram_mb,
                                    driver_version=parts[2],
                                    source="nvidia-smi",
                                )
                            )
                    if gpus:
                        return gpus
            except (OSError, subprocess.SubprocessError):
                continue

        if os.name == "nt":
            try:
                proc = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        (
                            "Get-CimInstance Win32_VideoController | "
                            "Select-Object Name,AdapterRAM,DriverVersion | ConvertTo-Json -Compress"
                        ),
                    ],
                    text=True,
                    capture_output=True,
                    timeout=15,
                    check=False,
                    creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    items = data if isinstance(data, list) else [data]
                    for item in items:
                        name = str(item.get("Name") or "").strip()
                        if not name:
                            continue
                        ram_bytes = item.get("AdapterRAM")
                        vram_mb = (
                            int(ram_bytes) // (1024 * 1024)
                            if isinstance(ram_bytes, (int, float)) and ram_bytes > 0
                            else None
                        )
                        gpus.append(
                            GpuDevice(
                                name=name,
                                vendor=_infer_vendor(name),
                                vram_mb=vram_mb,
                                driver_version=str(item.get("DriverVersion") or ""),
                                source="wmi_cim",
                            )
                        )
            except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
                pass
        return gpus

    def discover_audio_plugins(self) -> list[AudioPlugin]:
        """Discover VST3, CLAP, SFZ, and SF2 plugins across standard directories."""
        plugins: list[AudioPlugin] = []
        seen: set[str] = set()
        for root in self.audio_plugin_roots:
            stack: list[tuple[Path, int]] = [(root, 0)]
            while stack:
                current, depth = stack.pop()
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            lower = entry.name.lower()
                            for ext, fmt in AUDIO_PLUGIN_EXTENSIONS.items():
                                if lower.endswith(ext):
                                    norm = entry.path.lower()
                                    if norm not in seen:
                                        seen.add(norm)
                                        plugins.append(
                                            AudioPlugin(
                                                name=Path(entry.name).stem,
                                                format=fmt,
                                                path=entry.path,
                                            )
                                        )
                                    break
                            else:
                                if (
                                    entry.is_dir(follow_symlinks=False)
                                    and depth < self.max_depth
                                    and lower not in SKIP_DIRS
                                ):
                                    stack.append((Path(entry.path), depth + 1))
                except OSError:
                    continue
        return plugins

    def discover(self, *, include_gpus: bool = True, include_audio: bool = True) -> DiscoveryReceipt:
        """Run a full bounded-depth discovery scan and return a DiscoveryReceipt."""
        start = time.perf_counter()
        scanned_roots = [str(r) for r in self.app_roots]
        seen_paths: set[str] = set()
        candidates: list[str] = []

        for root in self.app_roots:
            root_depth = max(self.max_depth, 4) if ".ops" in root.parts and "tools" in root.parts else self.max_depth
            for candidate in _iter_executables(root, root_depth, self.max_candidates_per_root):
                key = str(candidate).lower()
                if key not in seen_paths:
                    seen_paths.add(key)
                    candidates.append(str(candidate))

        native_bin = self._resolve_native_binary()
        used_native = False
        binary_sha256: str | None = None
        fallback_reason: str | None = None
        apps: list[DiscoveredApp]

        if native_bin is not None:
            native_apps, sha, err = self._run_native_classifier(native_bin, candidates)
            if native_apps is not None:
                apps = native_apps
                used_native = True
                binary_sha256 = sha
                fallback_reason = None
            else:
                fallback_reason = err or "native classifier returned no result"
                apps = [classify_executable(p) for p in candidates]
        else:
            fallback_reason = f"native binary not found ({NATIVE_BIN_NAME})"
            apps = [classify_executable(p) for p in candidates]

        gpus = self.discover_gpus() if include_gpus else []
        audio_plugins = self.discover_audio_plugins() if include_audio else []
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        return DiscoveryReceipt(
            apps=apps,
            gpus=gpus,
            audio_plugins=audio_plugins,
            elapsed_ms=round(elapsed_ms, 2),
            used_native=used_native,
            binary_sha256=binary_sha256,
            fallback_reason=fallback_reason,
            platform_os=f"{platform.system()} {platform.release()}".strip(),
            scanned_roots=scanned_roots,
            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

    def publish_to_world_state(
        self, receipt: DiscoveryReceipt, fabric: Any | None = None
    ) -> bool:
        """Publish a DiscoveryReceipt to SharedWorldStateFabric if available."""
        target = fabric
        if target is None:
            try:
                from fractalpus.ghost_hands.world_state import (  # type: ignore[import-not-found]
                    SharedWorldStateFabric,
                )

                target = SharedWorldStateFabric()
            except (ImportError, OSError, RuntimeError, TypeError, ValueError):
                return False

        payload = receipt.to_dict()
        for method_name in ("publish_discovery", "publish", "update", "record"):
            method = getattr(target, method_name, None)
            if callable(method):
                try:
                    method("universal_apps", payload)
                    return True
                except TypeError:
                    try:
                        method(payload)
                        return True
                    except (OSError, RuntimeError, TypeError, ValueError):
                        return False
                except (OSError, RuntimeError, ValueError):
                    return False
        return False


def discover_universal_apps(
    *,
    app_roots: Sequence[str | Path] | None = None,
    audio_plugin_roots: Sequence[str | Path] | None = None,
    workspace_root: str | Path | None = None,
    extra_roots: Sequence[str | Path] | None = None,
    max_depth: int = 3,
    include_gpus: bool = True,
    include_audio: bool = True,
    native_bin_path: str | Path | None = None,
) -> DiscoveryReceipt:
    """Convenience wrapper to run UniversalAppRegistry.discover()."""
    registry = UniversalAppRegistry(
        app_roots=app_roots,
        audio_plugin_roots=audio_plugin_roots,
        workspace_root=workspace_root,
        extra_roots=extra_roots,
        max_depth=max_depth,
        native_bin_path=native_bin_path,
    )
    return registry.discover(include_gpus=include_gpus, include_audio=include_audio)


@dataclass(slots=True)
class WindowSurfaceMetadata:
    """Read-only metadata describing a live desktop window and its UIA/X11 controls."""

    window_title: str = ""
    class_name: str = ""
    wm_class: str = ""
    process_name: str = ""
    executable_path: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    uia_controls: list[dict[str, Any]] = field(default_factory=list)
    inspection_backend: str = "uia_readonly"


@dataclass(slots=True)
class ControlSurfaceNode:
    """A single dynamically discovered control node on a live window surface."""

    control_id: str
    name: str
    role: str
    bounds: tuple[int, int, int, int]
    source: str
    confidence: float = 0.9
    hardware_action_kind: str = "mouse_click"


@dataclass(slots=True)
class ControlSurfaceAdaptation:
    """Zero-overfitting control surface adaptation receipt (Canon Law 1)."""

    app_id: str
    display_name: str
    domain: str
    window_meta: WindowSurfaceMetadata
    controls: list[ControlSurfaceNode]
    vision_model: str = MODEL_SLUG_JEV_1_16_0
    vision_grounded: bool = False
    canon_law_1_verified: bool = True
    hardware_input_only: bool = True
    hardcoded_coordinate_tables: bool = False
    rejected: bool = False
    rejection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize adaptation receipt to a JSON-compatible dictionary."""
        return dataclasses.asdict(self)


def validate_canon_law_1_action(
    action_kind: str, channel: str = ""
) -> tuple[bool, str | None]:
    """Validate that an action uses only Canon Law 1 hardware input and no hollowing channels."""
    norm_action = str(action_kind or "").strip().lower()
    if norm_action not in ALLOWED_HARDWARE_ACTIONS:
        return (
            False,
            f"action_kind '{action_kind}' is not in ALLOWED_HARDWARE_ACTIONS",
        )

    norm_channel = str(channel or "").strip().lower()
    if norm_channel:
        if norm_channel in BANNED_HOLLOWING_CHANNELS:
            return (
                False,
                f"channel '{channel}' is in BANNED_HOLLOWING_CHANNELS",
            )
        for marker in _BANNED_CHANNEL_SUBSTRINGS:
            if marker in norm_channel:
                return (
                    False,
                    f"channel '{channel}' contains banned hollowing marker '{marker}'",
                )
    return True, None


def is_tkinter_standin_window(
    *,
    window_title: str = "",
    class_name: str = "",
    wm_class: str = "",
    process_name: str = "",
    executable_path: str = "",
) -> tuple[bool, str | None]:
    """Detect and reject Tkinter / wish / synthetic stand-in windows."""
    for field_name, raw_val in (("class_name", class_name), ("wm_class", wm_class)):
        val = str(raw_val or "").strip().lower()
        if not val:
            continue
        tokens = {t for t in _NON_ALNUM_RE.split(val) if t}
        matched = tokens & _TK_CLASS_TOKENS
        if matched:
            token = min(matched)
            return True, f"rejected Tkinter stand-in via {field_name}='{raw_val}' ({token})"

    for field_name, raw_val in (
        ("process_name", process_name),
        ("executable_path", executable_path),
    ):
        val = str(raw_val or "").strip()
        if not val:
            continue
        lower_val = val.lower()
        stem = Path(val).stem.lower()
        if stem in _TK_PROCESS_NAMES or any(
            marker in lower_val for marker in ("tk_standin", "tkinter_stub")
        ):
            return (
                True,
                f"rejected Tkinter stand-in via {field_name}='{raw_val}'",
            )

    lower_title = str(window_title or "").strip().lower()
    for marker in _TK_TITLE_MARKERS:
        if marker in lower_title:
            return (
                True,
                f"rejected Tkinter stand-in via window_title containing '{marker}'",
            )

    return False, None


def _normalize_bounds(raw: Any) -> tuple[int, int, int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        except (TypeError, ValueError):
            return (0, 0, 0, 0)
    return (0, 0, 0, 0)


def _probe_live_os_window() -> WindowSurfaceMetadata:
    """Perform safe, read-only foreground window inspection; fail-closed on errors."""
    if os.name == "nt":
        try:
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return WindowSurfaceMetadata(inspection_backend="win32_readonly")
            title_buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title_buf, 512)
            class_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_buf, 256)
            return WindowSurfaceMetadata(
                window_title=title_buf.value,
                class_name=class_buf.value,
                inspection_backend="win32_readonly",
            )
        except (OSError, AttributeError, ValueError):
            return WindowSurfaceMetadata(inspection_backend="win32_readonly")

    xprop = shutil.which("xprop")
    if xprop:
        try:
            root_proc = subprocess.run(
                [xprop, "-root", "_NET_ACTIVE_WINDOW"],
                text=True,
                capture_output=True,
                timeout=3,
                check=False,
                creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
            )
            if root_proc.returncode == 0 and "#" in root_proc.stdout:
                win_id = root_proc.stdout.split("#", 1)[1].strip().split()[0]
                if win_id and win_id != "0x0":
                    wm_proc = subprocess.run(
                        [xprop, "-id", win_id, "WM_CLASS", "_NET_WM_NAME"],
                        text=True,
                        capture_output=True,
                        timeout=3,
                        check=False,
                        creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
                    )
                    wm_class = ""
                    title = ""
                    for line in wm_proc.stdout.splitlines():
                        if line.startswith("WM_CLASS") and "=" in line:
                            wm_class = line.split("=", 1)[1].strip()
                        elif line.startswith("_NET_WM_NAME") and "=" in line:
                            title = line.split("=", 1)[1].strip().strip('"')
                    return WindowSurfaceMetadata(
                        window_title=title,
                        wm_class=wm_class,
                        inspection_backend="x11_xprop_readonly",
                    )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    return WindowSurfaceMetadata(inspection_backend="unavailable_readonly")


def inspect_live_window_surface(
    window_meta: WindowSurfaceMetadata | Mapping[str, Any] | None = None,
    *,
    probe_os: bool = False,
) -> WindowSurfaceMetadata:
    """Normalize provided window metadata or perform safe read-only OS window inspection."""
    if isinstance(window_meta, WindowSurfaceMetadata):
        return window_meta

    if isinstance(window_meta, Mapping):
        raw_controls = window_meta.get("uia_controls", [])
        uia_controls = (
            [dict(item) for item in raw_controls if isinstance(item, Mapping)]
            if isinstance(raw_controls, Sequence) and not isinstance(raw_controls, (str, bytes))
            else []
        )
        return WindowSurfaceMetadata(
            window_title=str(window_meta.get("window_title", "") or ""),
            class_name=str(window_meta.get("class_name", "") or ""),
            wm_class=str(window_meta.get("wm_class", "") or ""),
            process_name=str(window_meta.get("process_name", "") or ""),
            executable_path=str(window_meta.get("executable_path", "") or ""),
            bounds=_normalize_bounds(window_meta.get("bounds")),
            uia_controls=uia_controls,
            inspection_backend=str(
                window_meta.get("inspection_backend", "uia_readonly") or "uia_readonly"
            ),
        )

    if probe_os:
        return _probe_live_os_window()

    return WindowSurfaceMetadata()


def _build_control_node(
    raw: Mapping[str, Any], *, default_source: str, index: int
) -> ControlSurfaceNode | None:
    action_kind = str(raw.get("hardware_action_kind", "mouse_click") or "mouse_click")
    channel = str(raw.get("channel", "") or "")
    ok, _ = validate_canon_law_1_action(action_kind, channel=channel)
    if not ok:
        return None
    name = str(raw.get("name", "") or f"control_{index}")
    role = str(raw.get("role", "control") or "control")
    control_id = str(raw.get("control_id", "") or f"{default_source}-{index}")
    source = str(raw.get("source", default_source) or default_source)
    try:
        confidence = float(raw.get("confidence", 0.9))
    except (TypeError, ValueError):
        confidence = 0.9
    return ControlSurfaceNode(
        control_id=control_id,
        name=name,
        role=role,
        bounds=_normalize_bounds(raw.get("bounds")),
        source=source,
        confidence=confidence,
        hardware_action_kind=action_kind.strip().lower(),
    )


def adapt_control_surface(
    window_meta: WindowSurfaceMetadata | Mapping[str, Any],
    *,
    vision_grounder: Callable[[WindowSurfaceMetadata], Sequence[Mapping[str, Any]]] | None = None,
) -> ControlSurfaceAdaptation:
    """Dynamically adapt a live window's control surface under Canon Law 1 (zero overfitting)."""
    meta = inspect_live_window_surface(window_meta)

    target_hint = (
        meta.executable_path
        or meta.process_name
        or meta.wm_class
        or meta.window_title
        or "unknown_app"
    )
    classified = classify_executable(target_hint)

    is_tk, tk_reason = is_tkinter_standin_window(
        window_title=meta.window_title,
        class_name=meta.class_name,
        wm_class=meta.wm_class,
        process_name=meta.process_name,
        executable_path=meta.executable_path,
    )
    if is_tk:
        return ControlSurfaceAdaptation(
            app_id=classified.app_id,
            display_name=classified.display_name,
            domain=classified.domain,
            window_meta=meta,
            controls=[],
            vision_model=MODEL_SLUG_JEV_1_16_0,
            vision_grounded=False,
            canon_law_1_verified=False,
            hardware_input_only=True,
            hardcoded_coordinate_tables=False,
            rejected=True,
            rejection_reason=tk_reason,
        )

    controls: list[ControlSurfaceNode] = []
    for idx, raw_ctrl in enumerate(meta.uia_controls):
        node = _build_control_node(
            raw_ctrl, default_source=meta.inspection_backend or "uia_readonly", index=idx
        )
        if node is not None:
            controls.append(node)

    vision_grounded = False
    if vision_grounder is not None:
        grounded_raw = vision_grounder(meta)
        vision_grounded = True
        for idx, raw_ctrl in enumerate(grounded_raw):
            if not isinstance(raw_ctrl, Mapping):
                continue
            ctrl_payload = dict(raw_ctrl)
            ctrl_payload["source"] = "jev_vision_grounded"
            node = _build_control_node(
                ctrl_payload, default_source="jev_vision_grounded", index=idx
            )
            if node is not None:
                controls.append(node)

    return ControlSurfaceAdaptation(
        app_id=classified.app_id,
        display_name=classified.display_name,
        domain=classified.domain,
        window_meta=meta,
        controls=controls,
        vision_model=MODEL_SLUG_JEV_1_16_0,
        vision_grounded=vision_grounded,
        canon_law_1_verified=True,
        hardware_input_only=True,
        hardcoded_coordinate_tables=False,
        rejected=False,
        rejection_reason=None,
    )


def _main() -> None:
    parser = argparse.ArgumentParser(description="Discover installed desktop apps, GPUs, and audio plugins.")
    parser.add_argument("--no-gpu", action="store_true", help="Skip GPU discovery")
    parser.add_argument("--no-audio", action="store_true", help="Skip audio plugin discovery")
    parser.add_argument("--max-depth", type=int, default=3, help="Max directory scan depth")
    parser.add_argument(
        "--adapt-surface-json",
        type=str,
        default=None,
        help="JSON string of WindowSurfaceMetadata to adapt dynamically under Canon Law 1",
    )
    args = parser.parse_args()

    if args.adapt_surface_json is not None:
        payload = json.loads(args.adapt_surface_json)
        adaptation = adapt_control_surface(payload)
        print(json.dumps(adaptation.to_dict(), indent=2))
        return

    receipt = discover_universal_apps(
        max_depth=args.max_depth,
        include_gpus=not args.no_gpu,
        include_audio=not args.no_audio,
    )
    print(json.dumps(receipt.to_dict(), indent=2))


if __name__ == "__main__":
    _main()
