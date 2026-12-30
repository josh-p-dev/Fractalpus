from __future__ import annotations

import importlib.util
import json
import os
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.constants import (
    _MAX_JSONL_TAIL_BYTES,
    _RE_LINUX_USER_HOME,
    _RE_MAC_USER_HOME,
    _RE_POSIX_EXT_BIN,
    _RE_WIN_APPDATA,
    _RE_WIN_LOCALAPPDATA,
    _RE_WIN_PROG_FILES,
    _RE_WIN_USER_PROFILE,
)


def _normalize_sep(text: str) -> str:
    return text.replace("\\", "/")


def _replace_prefix_ci(text: str, prefix: str, replacement: str) -> str:
    if not prefix:
        return text
    norm_text = _normalize_sep(text)
    norm_prefix = _normalize_sep(prefix).rstrip("/")
    if not norm_prefix or norm_prefix in {".", "/"}:
        return norm_text
    pattern = re.compile(re.escape(norm_prefix), re.IGNORECASE)
    return pattern.sub(replacement, norm_text)


def _sanitize_path_text(
    text: str,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> str:
    """Replace machine-local paths and usernames with symbolic labels."""
    if not text:
        return ""
    out = _normalize_sep(str(text))

    # Replace explicit repo/ops prefixes first so they map to <repo>/.ops or <repo>.
    if ops_dir is not None and repo_root is not None:
        try:
            rel_ops = ops_dir.resolve().relative_to(repo_root.resolve())
            ops_label = f"<repo>/{rel_ops.as_posix()}" if rel_ops.parts else "<repo>"
        except ValueError:
            ops_label = "<ops>"
        out = _replace_prefix_ci(out, str(ops_dir.resolve()), ops_label)
        out = _replace_prefix_ci(out, str(ops_dir), ops_label)
    elif ops_dir is not None:
        out = _replace_prefix_ci(out, str(ops_dir.resolve()), "<ops>")
        out = _replace_prefix_ci(out, str(ops_dir), "<ops>")

    if repo_root is not None:
        out = _replace_prefix_ci(out, str(repo_root.resolve()), "<repo>")
        out = _replace_prefix_ci(out, str(repo_root), "<repo>")

    # Replace well-known user environment directories.
    env_pairs = (
        ("LOCALAPPDATA", "<localappdata>"),
        ("APPDATA", "<appdata>"),
        ("USERPROFILE", "<user-home>"),
        ("HOME", "<user-home>"),
    )
    for env_name, label in env_pairs:
        val = os.environ.get(env_name, "").strip()
        if val and len(val) >= 3:
            out = _replace_prefix_ci(out, val, label)

    # Generic fallback patterns for paths captured from probe files or logs.
    out = _RE_WIN_LOCALAPPDATA.sub("<localappdata>", out)
    out = _RE_WIN_APPDATA.sub("<appdata>", out)
    out = _RE_WIN_USER_PROFILE.sub("<user-home>", out)
    out = _RE_MAC_USER_HOME.sub("<user-home>", out)
    out = _RE_LINUX_USER_HOME.sub("<user-home>", out)
    out = _RE_WIN_PROG_FILES.sub(
        lambda m: f"<external-bin>/{Path(_normalize_sep(m.group(0))).name}", out
    )
    out = _RE_POSIX_EXT_BIN.sub(
        lambda m: f"<external-bin>/{Path(m.group(0)).name}", out
    )
    return out


def _sanitize_value(
    value: Any,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> Any:
    """Recursively sanitize strings inside mappings, lists, and tuples."""
    if isinstance(value, str):
        return _sanitize_path_text(value, repo_root=repo_root, ops_dir=ops_dir)
    if isinstance(value, Path):
        return _sanitize_path_text(str(value), repo_root=repo_root, ops_dir=ops_dir)
    if isinstance(value, Mapping):
        return {
            str(k): _sanitize_value(v, repo_root=repo_root, ops_dir=ops_dir)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(item, repo_root=repo_root, ops_dir=ops_dir) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item, repo_root=repo_root, ops_dir=ops_dir) for item in value]
    return value


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse ISO-8601 timestamp safely on Python 3.10+ (normalizing trailing Z)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_age_hours(latest: datetime | None, now_utc: datetime) -> float | None:
    if latest is None:
        return None
    delta_s = (now_utc.astimezone(timezone.utc) - latest.astimezone(timezone.utc)).total_seconds()
    if delta_s < 0:
        return 0.0
    return round(delta_s / 3600.0, 2)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - fail-open JSON reader
        return None


def _read_jsonl_tail(
    path: Path,
    *,
    max_bytes: int = _MAX_JSONL_TAIL_BYTES,
) -> tuple[list[dict[str, Any]], bool]:
    """Read up to ``max_bytes`` from the tail of a JSONL file as dict rows."""
    try:
        if not path.is_file():
            return [], False
        size = path.stat().st_size
        if size <= 0:
            return [], False
        truncated = size > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Drop partial first line when seeking mid-file.
                nl_idx = raw.find(b"\n")
                if nl_idx != -1:
                    raw = raw[nl_idx + 1 :]
            else:
                raw = fh.read()
        rows: list[dict[str, Any]] = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows, truncated
    except Exception:  # noqa: BLE001 - fail-open JSONL tail reader
        return [], False


def _count_jsonl_nonempty_tail(
    path: Path,
    *,
    max_bytes: int = _MAX_JSONL_TAIL_BYTES,
) -> tuple[int, bool]:
    try:
        if not path.is_file():
            return 0, False
        size = path.stat().st_size
        if size <= 0:
            return 0, False
        truncated = size > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(size - max_bytes)
                raw = fh.read()
                nl_idx = raw.find(b"\n")
                if nl_idx != -1:
                    raw = raw[nl_idx + 1 :]
            else:
                raw = fh.read()
        count = sum(1 for ln in raw.splitlines() if ln.strip())
        return count, truncated
    except Exception:  # noqa: BLE001 - fail-open JSONL line counter
        return 0, False


def _safe_mtime_ns(path: Path) -> int:
    try:
        return int(path.stat().st_mtime_ns)
    except OSError:
        return 0


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:  # noqa: BLE001 - fail-open module availability probe
        return False


def _resolve_ops_dir(repo_root: Path, ops_dir: str | Path | None) -> Path:
    if ops_dir is not None:
        p = Path(ops_dir)
        return p if p.is_absolute() else (repo_root / p)
    return repo_root / ".ops"


def _resolve_timestamp_from_row(row: Mapping[str, Any]) -> datetime | None:
    for key in (
        "timestamp_utc",
        "ts_utc",
        "recorded_utc",
        "created_utc",
        "updated_utc",
        "probed_utc",
    ):
        dt = _parse_iso_utc(row.get(key))
        if dt is not None:
            return dt
    return None


def _max_dt(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)
