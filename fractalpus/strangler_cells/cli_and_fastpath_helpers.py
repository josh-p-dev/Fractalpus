"""Pure, stateless helper cells extracted from ``cli_fastpath.py``.

FG-3 #8929 (Epic #8923) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.cli_fastpath`` at module
  load time.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
- Minimal top-level imports (``os``, ``sys``, ``typing``) to preserve
  cold-start latency when imported by ``fractalpus.cli_fastpath``.
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Pure helpers extracted from fractalpus.cli_fastpath
# ---------------------------------------------------------------------------


def has_plugin_markers(path: str) -> bool:
    """Return ``True`` when ``path`` looks like a Fractalpus plugin root."""
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) or os.path.isdir(
        os.path.join(path, "pcp")
    )


def has_full_plugin_markers(path: str) -> bool:
    """Return ``True`` when ``path`` has both ``fractalpus.config.json`` and ``scripts/``."""
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) and os.path.isdir(
        os.path.join(path, "scripts")
    )


def read_version_from_plugin_json_fast(plugin_root: str) -> str | None:
    """Read ``version`` from ``plugin.json`` under ``plugin_root``, or ``None``."""
    meta_path = os.path.join(plugin_root, "plugin.json")
    if not os.path.isfile(meta_path):
        return None
    import json

    try:
        with open(meta_path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        ver = data.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None


def read_version_from_pyproject_fast(plugin_root: str) -> str | None:
    """Read ``[project].version`` from ``pyproject.toml`` without ``tomllib``."""
    pyproject_path = os.path.join(plugin_root, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return None
    try:
        with open(pyproject_path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return None
    in_project = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project and stripped.startswith("version"):
            key, sep, val = stripped.partition("=")
            if sep and key.strip() == "version":
                cand = val.strip()
                if len(cand) >= 2 and cand[0] == cand[-1] and cand[0] in ("'", '"'):
                    inner = cand[1:-1].strip()
                    if inner:
                        return inner
    return None


def write_stdout_safe(text: str) -> int:
    """Write text to ``sys.stdout``, tolerating ``BrokenPipeError``."""
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        return 0
    return 0


def is_root_help_fast(argv: list[str]) -> tuple[bool, bool]:
    """Return ``(is_root_help, show_all)`` without importing ``domain_router``."""
    if not argv:
        return (False, False)
    for tok in argv:
        if tok not in ("-h", "--help", "--all"):
            return (False, False)
    has_help = any(tok in ("-h", "--help") for tok in argv)
    return (has_help, "--all" in argv) if has_help else (False, False)


def discover_bus_subcommands_fast(pkg_dir: str) -> list[tuple[str, str]]:
    """Zero-import scan of ``bus/*.py`` and ``bus_cells/*.py`` under ``pkg_dir``."""
    import re

    add_parser_re = re.compile(
        r"""\.add_parser\(\s*["']([a-zA-Z0-9][a-zA-Z0-9_\-]*)["'](?:[^)]*?\bhelp\s*=\s*["']([^"']*)["'])?""",
        re.DOTALL,
    )
    seen: dict[str, str] = {}
    for subdir in ("bus", "bus_cells"):
        target_dir = os.path.join(pkg_dir, subdir)
        if not os.path.isdir(target_dir):
            continue
        try:
            entries = sorted(os.listdir(target_dir))
        except OSError:
            continue
        for name in entries:
            if not name.endswith(".py") or name.startswith("_"):
                continue
            fpath = os.path.join(target_dir, name)
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except OSError:
                continue
            if "add_parser(" not in text:
                continue
            for match in add_parser_re.finditer(text):
                cmd = match.group(1).strip()
                help_txt = " ".join((match.group(2) or "").split())
                if not cmd or cmd.startswith("_"):
                    continue
                if cmd not in seen or (help_txt and not seen[cmd]):
                    seen[cmd] = help_txt
    if not seen:
        return []
    seen.setdefault("shatter", "AST-disjoint wave shattering over fractalpus.bus.shatter.")
    return sorted(seen.items(), key=lambda kv: kv[0])


def format_bus_root_help_from_subcommands(subcmds: list[tuple[str, str]]) -> str | None:
    """Format concise ``fractalpus bus --help`` output from discovered subcommands."""
    if not subcmds:
        return None
    lines = [
        "usage: fractalpus bus [-h] [--self-test] <command> ...",
        "",
        "Portable Fractalpus Multi-Level Full-Conversation Bus.",
        "",
        "commands:",
    ]
    for name, help_txt in subcmds:
        if help_txt:
            lines.append(f"  {name:24s}{help_txt}")
        else:
            lines.append(f"  {name}")
    lines.extend(
        [
            "",
            "options:",
            "  -h, --help              show this help message and exit",
            "  --self-test             run org_bus self-test",
            "",
            "Run 'fractalpus bus <command> --help' for command-specific options.",
        ]
    )
    return "\n".join(lines) + "\n"


def fast_deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = fast_deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def fast_read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path`` with UTF-8 BOM tolerance."""
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def normalize_fast_exit_code(code: Any) -> int:
    """Normalize a handler return value into an integer exit code."""
    if code is None:
        return 0
    if isinstance(code, bool):
        return 0 if code else 1
    if isinstance(code, int):
        return code
    return 1


def to_jsonable(obj: Any) -> Any:
    """Recursively convert Python objects into JSON-serializable values."""
    from dataclasses import asdict, is_dataclass
    from pathlib import Path

    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return to_jsonable(asdict(obj))
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in obj]
    return str(obj)


__all__ = [
    "discover_bus_subcommands_fast",
    "fast_deep_merge",
    "fast_read_json_dict",
    "format_bus_root_help_from_subcommands",
    "has_full_plugin_markers",
    "has_plugin_markers",
    "is_root_help_fast",
    "normalize_fast_exit_code",
    "read_version_from_plugin_json_fast",
    "read_version_from_pyproject_fast",
    "to_jsonable",
    "utc_now_iso",
    "write_stdout_safe",
]
