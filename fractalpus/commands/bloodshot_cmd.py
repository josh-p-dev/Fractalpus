"""Self-registering cellular CLI cell for ``fractalpus bloodshot``.

Dispatches to the compiled native Blood binary (``fractalpus-native bloodshot``
or standalone ``fractalpus_bloodshot``) when available, or falls back cleanly
to the pure-stdlib Python runtime (``fractalpus.bloodshot_runtime``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from fractalpus.bloodshot_runtime import dispatch_python
from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_EXIT_NOT_YET_LINKED = 78


def _is_unified_binary(path: Path) -> bool:
    return "bloodshot" not in path.stem.lower()


def _resolve_native_binary() -> tuple[Path, bool] | None:
    """Return ``(binary_path, is_unified)`` if a compiled native binary exists."""
    # Priority 1: explicit FRACTALPUS_NATIVE_BIN env var (path or bare command name)
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return (p, _is_unified_binary(p))
        which_env = shutil.which(env_bin)
        if which_env:
            wp = Path(which_env)
            if wp.is_file():
                return (wp, _is_unified_binary(wp))

    suffix = ".exe" if os.name == "nt" else ""

    # Priority 2: repo-local and CWD-local build/staging paths
    roots: list[Path] = []
    repo_root = Path(__file__).resolve().parents[2]
    roots.append(repo_root)
    try:
        cwd_root = Path.cwd().resolve()
        if cwd_root != repo_root:
            roots.append(cwd_root)
    except OSError:
        pass

    for root in roots:
        local_candidates = [
            (root / ".ops" / "native_bin" / f"fractalpus-native{suffix}", True),
            (root / ".ops" / "native_bin" / f"fractalpus_bloodshot{suffix}", False),
            (root / ".ops" / "bin" / f"fractalpus-native{suffix}", True),
            (root / "fractalpus-native" / "target" / "release" / f"fractalpus-native{suffix}", True),
            (root / "fractalpus-native" / "target" / "release" / f"fractalpus_bloodshot{suffix}", False),
        ]
        for path, is_unified in local_candidates:
            if path.is_file():
                return (path, is_unified)

    # Priority 3: PATH discovery
    path_names: list[tuple[str, bool]] = [("fractalpus-native", True)]
    if os.name == "nt":
        path_names.append(("fractalpus-native.exe", True))
    path_names.append(("fractalpus_bloodshot", False))
    if os.name == "nt":
        path_names.append(("fractalpus_bloodshot.exe", False))
    for cmd_name, is_unified in path_names:
        found = shutil.which(cmd_name)
        if found:
            fp = Path(found)
            if fp.is_file():
                return (fp, is_unified)

    # Priority 4: standard user / interpreter install directories
    home = Path.home()
    py_dir = Path(sys.executable).resolve().parent
    std_candidates: list[tuple[Path, bool]] = [
        (home / ".local" / "bin" / f"fractalpus-native{suffix}", True),
        (home / ".local" / "bin" / f"fractalpus_bloodshot{suffix}", False),
        (home / ".fractalpus" / "bin" / f"fractalpus-native{suffix}", True),
        (py_dir / f"fractalpus-native{suffix}", True),
    ]
    if os.name == "nt":
        std_candidates.append((py_dir / "Scripts" / "fractalpus-native.exe", True))
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            std_candidates.append(
                (Path(local_app_data) / "Programs" / "Fractalpus" / "bin" / "fractalpus-native.exe", True)
            )
    for path, is_unified in std_candidates:
        if path.is_file():
            return (path, is_unified)

    return None


def _parse_engine_flag(argv: list[str]) -> tuple[str, list[str]]:
    engine = "auto"
    forwarded: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--engine" and i + 1 < len(argv):
            engine = argv[i + 1].strip().lower()
            i += 2
        elif tok.startswith("--engine="):
            engine = tok.split("=", 1)[1].strip().lower()
            i += 1
        else:
            forwarded.append(tok)
            i += 1
    return engine, forwarded


def dispatch_bloodshot(argv: list[str]) -> int:
    """Passthrough handler for ``fractalpus bloodshot ...``."""
    engine, forwarded = _parse_engine_flag(argv)
    if engine not in {"auto", "native", "python"}:
        print(
            f"fractalpus bloodshot: invalid --engine '{engine}' (expected auto|native|python)",
            file=sys.stderr,
        )
        return 2

    if engine in {"auto", "native"}:
        resolved = _resolve_native_binary()
        if resolved is not None:
            exe, is_unified = resolved
            cmd = [str(exe), *(["bloodshot"] if is_unified else []), *forwarded]
            try:
                try:
                    proc = subprocess.run(cmd, check=False, **headless_subprocess_kwargs())
                except TypeError:
                    proc = subprocess.run(cmd, check=False)  # headless-spawn-ok
                if engine == "auto" and proc.returncode == _EXIT_NOT_YET_LINKED:
                    return dispatch_python(forwarded)
                return int(proc.returncode)
            except OSError as exc:
                if engine == "native":
                    print(f"fractalpus bloodshot: failed to run native binary '{exe}': {exc}", file=sys.stderr)
                    return 1
        elif engine == "native":
            print(
                "fractalpus bloodshot: --engine native requested, but no compiled native binary was found "
                "(set FRACTALPUS_NATIVE_BIN or build fractalpus-native/cli).",
                file=sys.stderr,
            )
            return 1

    return dispatch_python(forwarded)


COMMAND_SPEC = CommandSpec(
    name="bloodshot",
    help="Reusable Bloodshot WGSL parity guide, doctor, audit (BS001-BS018), scaffold, sync & runner.",
    group="native",
    passthrough=True,
    dispatch=dispatch_bloodshot,
    priority=90,
)
