"""Pure, stateless helper cells extracted from ``rsi/cli.py`` & ``cli_fastpath.py``.

FG-3 #8929 (Epic #8923) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.rsi.cli`` or
  ``fractalpus.cli_fastpath`` at module load time.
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
    from collections.abc import Mapping, Sequence
    from pathlib import Path

EXIT_IMMUTABLE_RAIL = 3


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Pure helpers extracted from fractalpus.rsi.cli
# ---------------------------------------------------------------------------


def wants_json(argv: Sequence[str]) -> bool:
    """Return ``True`` when ``--json`` appears in CLI arguments."""
    return "--json" in argv


def emit_output(
    payload: Mapping[str, Any],
    *,
    as_json: bool,
    text: str | None = None,
    stream: Any = None,
) -> None:
    """Emit structured JSON or human-readable text to a stream."""
    import json

    out = stream if stream is not None else sys.stdout
    if as_json:
        out.write(json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    else:
        out.write((text if text is not None else json.dumps(dict(payload), sort_keys=True)) + "\n")


def parse_csv_or_list(values: Sequence[str] | str | None) -> list[str]:
    """Normalize a comma-separated string or sequence of strings into a flat list."""
    if values is None:
        return []
    raw_items = [values] if isinstance(values, str) else list(values)
    result: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def resolve_ops_dir(repo_root: str, ops_dir: str | None) -> Path:
    """Resolve the active ``.ops`` directory path."""
    from pathlib import Path

    if ops_dir is not None:
        return Path(ops_dir)
    return Path(repo_root) / ".ops"


def immutable_violation_payload(
    exc: Exception,
    *,
    exit_code: int = EXIT_IMMUTABLE_RAIL,
) -> dict[str, Any]:
    """Build a structured payload describing an immutable rail violation."""
    return {
        "ok": False,
        "error": "immutable_rail_violation",
        "exit_code": exit_code,
        "violation_code": getattr(exc, "violation_code", getattr(exc, "code", "NC-RAIL-01")),
        "target": str(getattr(exc, "target", "")),
        "reason": str(getattr(exc, "reason", str(exc))),
        "details": dict(getattr(exc, "details", {}) or {}),
    }


def count_jsonl_lines(path: Path) -> int:
    """Count non-empty lines in a JSONL file, returning 0 if missing or unreadable."""
    if not path.is_file():
        return 0
    count = 0
    try:
        with path.open("rb") as fh:
            for line in fh:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


def coerce_nonneg_int(value: Any) -> int:
    """Coerce a value to a non-negative integer, rejecting booleans."""
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def extract_shadow_eval_count(result: Any) -> int:
    """Count evaluated candidates from a shadow-eval result mapping."""
    from collections.abc import Mapping

    if not isinstance(result, Mapping):
        return 0
    raw_results = result.get("results")
    if isinstance(raw_results, list):
        return sum(
            1
            for item in raw_results
            if isinstance(item, Mapping)
            and str(item.get("status") or "").strip().lower() == "evaluated"
        )
    if "candidates_evaluated" in result:
        return coerce_nonneg_int(result.get("candidates_evaluated"))
    return 1 if str(result.get("status") or "").strip().lower() == "evaluated" else 0


def is_rollback_effective(result: Any) -> bool:
    """Return ``True`` when a rollback result mapping represents an effective rollback."""
    from collections.abc import Mapping

    if not isinstance(result, Mapping) or bool(result.get("dry_run", False)):
        return False
    if result.get("rolled_back") is True:
        return True
    status = str(result.get("status") or "").strip().lower()
    event_type = str(result.get("event_type") or "").strip().lower()
    return status == "rolled_back" or event_type == "rollback"


def apply_unified_diff_best_effort(before_text: str | None, diff_text: str) -> str | None:
    """Apply a unified diff to ``before_text`` in memory, or return ``None`` on mismatch."""
    import re

    if before_text is None or "@@ " not in diff_text:
        return None
    hunk_header_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    orig_lines = before_text.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    idx = 0
    saw_hunk = False

    while idx < len(diff_lines):
        header = diff_lines[idx]
        m = hunk_header_re.match(header)
        if not m:
            idx += 1
            continue
        saw_hunk = True
        old_start = int(m.group(1))
        target_pos = max(old_start - 1, 0) if old_start > 0 else 0
        if target_pos < pos or target_pos > len(orig_lines):
            return None
        out.extend(orig_lines[pos:target_pos])
        pos = target_pos
        idx += 1

        while idx < len(diff_lines):
            line = diff_lines[idx]
            if line.startswith(("@@ ", "diff --git ")):
                break
            if line.startswith("\\"):
                idx += 1
                continue
            if line.startswith(" "):
                expected = line[1:]
                if pos >= len(orig_lines) or orig_lines[pos].rstrip("\r\n") != expected.rstrip(
                    "\r\n"
                ):
                    return None
                out.append(orig_lines[pos])
                pos += 1
            elif line.startswith("-"):
                expected = line[1:]
                if pos >= len(orig_lines) or orig_lines[pos].rstrip("\r\n") != expected.rstrip(
                    "\r\n"
                ):
                    return None
                pos += 1
            elif line.startswith("+"):
                out.append(line[1:])
            else:
                break
            idx += 1

    if not saw_hunk:
        return None
    out.extend(orig_lines[pos:])
    return "".join(out)


def strip_diff_path_prefix(raw: str) -> str | None:
    """Strip ``a/`` or ``b/`` prefixes and tab metadata from a unified diff path."""
    cleaned = raw.strip().split("\t", 1)[0].strip()
    if not cleaned or cleaned == "/dev/null":
        return None
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    return cleaned or None


def split_unified_diff_sections(diff_text: str) -> list[tuple[str | None, str | None, bool, str]]:
    """Split a unified diff into ``(old_relpath, new_relpath, is_deleted, section_text)``."""
    lines = diff_text.splitlines(keepends=True)
    raw_sections: list[str] = []

    if any(line.startswith("diff --git ") for line in lines):
        cur: list[str] = []
        for line in lines:
            if line.startswith("diff --git ") and cur:
                raw_sections.append("".join(cur))
                cur = [line]
            else:
                cur.append(line)
        if cur:
            raw_sections.append("".join(cur))
    else:
        cur = []
        in_file = False
        for line in lines:
            if line.startswith("--- ") and in_file:
                raw_sections.append("".join(cur))
                cur = [line]
            else:
                if line.startswith("--- "):
                    in_file = True
                cur.append(line)
        if cur:
            raw_sections.append("".join(cur))

    parsed: list[tuple[str | None, str | None, bool, str]] = []
    for sec in raw_sections:
        old_path: str | None = None
        new_path: str | None = None
        is_deleted = False
        for line in sec.splitlines():
            if line.startswith("--- "):
                old_path = strip_diff_path_prefix(line[4:])
            elif line.startswith("+++ "):
                raw_new = line[4:].strip().split("\t", 1)[0].strip()
                if raw_new == "/dev/null":
                    is_deleted = True
                    new_path = None
                else:
                    new_path = strip_diff_path_prefix(raw_new)
        if old_path is not None or new_path is not None or is_deleted:
            parsed.append((old_path, new_path, is_deleted, sec))
    return parsed


def read_json_mapping_safe(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning ``None`` on error or non-dict payload."""
    import json

    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def collect_candidate_target_paths(candidate: Mapping[str, Any]) -> list[str]:
    """Collect deduplicated target paths from an RSI candidate mapping."""
    paths: list[str] = []
    raw_many = candidate.get("target_paths")
    if isinstance(raw_many, str) and raw_many.strip():
        paths.append(raw_many.strip())
    elif isinstance(raw_many, (list, tuple)):
        for item in raw_many:
            cleaned = str(item).strip()
            if cleaned:
                paths.append(cleaned)
    raw_one = candidate.get("target")
    if isinstance(raw_one, str) and raw_one.strip():
        cleaned_one = raw_one.strip()
        if cleaned_one not in paths:
            paths.append(cleaned_one)
    return paths


def read_candidate_diff_text(candidate: Mapping[str, Any]) -> str:
    """Extract diff/patch text from a candidate mapping or its ``patch_file``."""
    from pathlib import Path

    raw_diff = candidate.get("diff_text")
    if isinstance(raw_diff, str) and raw_diff:
        return raw_diff
    raw_patch = candidate.get("patch")
    if isinstance(raw_patch, str) and raw_patch:
        return raw_patch
    patch_file = candidate.get("patch_file")
    if isinstance(patch_file, str) and patch_file.strip():
        patch_path = Path(patch_file)
        if patch_path.is_file():
            try:
                return patch_path.read_text(encoding="utf-8")
            except OSError:
                return ""
    return ""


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
    "EXIT_IMMUTABLE_RAIL",
    "apply_unified_diff_best_effort",
    "coerce_nonneg_int",
    "collect_candidate_target_paths",
    "count_jsonl_lines",
    "discover_bus_subcommands_fast",
    "emit_output",
    "extract_shadow_eval_count",
    "fast_deep_merge",
    "fast_read_json_dict",
    "format_bus_root_help_from_subcommands",
    "has_full_plugin_markers",
    "has_plugin_markers",
    "immutable_violation_payload",
    "is_rollback_effective",
    "is_root_help_fast",
    "normalize_fast_exit_code",
    "parse_csv_or_list",
    "read_candidate_diff_text",
    "read_json_mapping_safe",
    "read_version_from_plugin_json_fast",
    "read_version_from_pyproject_fast",
    "resolve_ops_dir",
    "split_unified_diff_sections",
    "strip_diff_path_prefix",
    "to_jsonable",
    "utc_now_iso",
    "wants_json",
    "write_stdout_safe",
]
