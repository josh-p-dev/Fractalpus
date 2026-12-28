"""Self-registering cellular CLI cell for ``fractalpus bloodshot``.

Dispatches to the compiled native Blood binary (``fractalpus-native bloodshot``
or standalone ``fractalpus_bloodshot``) when available, or falls back cleanly
to the pure-stdlib Python runtime (``fractalpus.bloodshot_runtime``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from fractalpus.bloodshot_runtime import dispatch_python
from fractalpus.commands import CommandSpec


def _resolve_native_binary() -> tuple[Path, bool] | None:
    """Return ``(binary_path, is_unified)`` if a compiled native binary exists."""
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            is_unified = "bloodshot" not in p.stem.lower()
            return (p, is_unified)

    repo_root = Path(__file__).resolve().parents[2]
    suffix = ".exe" if os.name == "nt" else ""
    candidates = [
        (repo_root / ".ops" / "native_bin" / f"fractalpus-native{suffix}", True),
        (repo_root / ".ops" / "native_bin" / f"fractalpus_bloodshot{suffix}", False),
        (repo_root / "fractalpus-native" / "target" / "release" / f"fractalpus-native{suffix}", True),
        (repo_root / "fractalpus-native" / "target" / "release" / f"fractalpus_bloodshot{suffix}", False),
    ]
    for path, is_unified in candidates:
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
                proc = subprocess.run(cmd, check=False)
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
