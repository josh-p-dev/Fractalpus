"""Mid-upgrade ``degraded_organs.jsonl`` self-heal verifier (stdlib-only).

Correlates ``ModuleNotFoundError`` records in ``.ops/degraded_organs.jsonl``
against *committed* upgrade swap windows recorded by :class:`RollbackJournal`.
If a logged missing module is verified importable post-upgrade via
``importlib.util.find_spec``, the row is atomically archived to
``.ops/degraded_organs.healed.jsonl`` with UTC heal metadata.

Strict preservation guarantees:
- Unimportable modules are retained loud in ``.ops/degraded_organs.jsonl``.
- Non-``ModuleNotFoundError`` errors are always preserved.
- Errors outside committed ``STAGING -> ... -> COMMITTED`` windows are preserved.
- Uncommitted/active (``STAGING``, ``CANARY``) or ``ROLLED_BACK`` windows never
  trigger archiving.
- ``.ops/degraded_organs.jsonl`` is never blindly cleared.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.rollback_journal import (
    RollbackJournal,
    parse_utc_timestamp,
)

DEGRADED_ORGANS_FILENAME = "degraded_organs.jsonl"
HEALED_ORGANS_FILENAME = "degraded_organs.healed.jsonl"
DEFAULT_ROLLBACK_JOURNAL_FILENAME = "rollback_journal.json"

_MODULE_NOT_FOUND_RE = re.compile(
    r"""No\s+module\s+named\s+['"]([^'"]+)['"]""",
    re.IGNORECASE,
)
_DOTTED_IDENT_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)


def _utc_now_iso() -> str:
    """Return current timezone.utc timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _extract_row_timestamp(row: dict[str, Any]) -> datetime | None:
    """Extract a timezone-aware UTC timestamp from ``utc`` or ``timestamp``."""
    raw = row.get("utc")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = row.get("timestamp")
    return parse_utc_timestamp(raw)


def extract_missing_module(row: dict[str, Any]) -> str | None:
    """Extract a candidate Python module name from a ``ModuleNotFoundError`` row."""
    error_text = str(row.get("error") or "")
    match = _MODULE_NOT_FOUND_RE.search(error_text)
    if match:
        candidate = match.group(1).strip()
        if _DOTTED_IDENT_RE.match(candidate):
            return candidate

    mod_field = row.get("module")
    if isinstance(mod_field, str):
        candidate = mod_field.strip()
        if _DOTTED_IDENT_RE.match(candidate):
            return candidate

    organ_field = row.get("organ")
    if isinstance(organ_field, str):
        candidate = organ_field.strip()
        if _DOTTED_IDENT_RE.match(candidate):
            return candidate

    return None


def is_module_importable(
    module_name: str,
    *,
    finder: Callable[[str], Any] | None = None,
) -> bool:
    """Return True iff ``module_name`` resolves to a non-None import spec."""
    if not module_name or not _DOTTED_IDENT_RE.match(module_name):
        return False
    find_spec_fn = finder if finder is not None else importlib.util.find_spec
    try:
        spec = find_spec_fn(module_name)
    except (ModuleNotFoundError, ValueError, ImportError):
        return False
    return spec is not None


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via temp file + fsync + ``os.replace``."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _serialize_jsonl_row(row: dict[str, Any]) -> str:
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"))


def _atomic_append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    """Atomically append JSONL rows while preserving any existing content."""
    if not rows:
        return
    existing = ""
    if path.is_file():
        existing = path.read_text(encoding="utf-8", errors="replace")
        if existing and not existing.endswith("\n"):
            existing += "\n"
    addition = "\n".join(_serialize_jsonl_row(r) for r in rows) + "\n"
    _atomic_write_text(path, existing + addition)


def _atomic_write_lines(path: Path, lines: list[str]) -> None:
    """Atomically rewrite a JSONL file from raw serialized lines."""
    content = ("\n".join(lines) + "\n") if lines else ""
    _atomic_write_text(path, content)


def _in_any_window(
    ts: datetime,
    windows: list[tuple[datetime, datetime, dict[str, Any]]],
    grace: timedelta,
) -> dict[str, Any] | None:
    """Return metadata for the first committed window containing ``ts``."""
    for start_ts, end_ts, meta in windows:
        if (start_ts - grace) <= ts <= (end_ts + grace):
            return meta
    return None


@dataclass
class MidUpgradeHealResult:
    """Structured summary of a mid-upgrade degraded-organ heal pass."""

    healed_count: int = 0
    remaining_count: int = 0
    remaining_real_errors: int = 0
    healed_rows: list[dict[str, Any]] = field(default_factory=list)
    remaining_rows: list[dict[str, Any]] = field(default_factory=list)
    committed_windows_checked: int = 0
    degraded_path: str = ""
    healed_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "healed_count": self.healed_count,
            "remaining_count": self.remaining_count,
            "remaining_real_errors": self.remaining_real_errors,
            "healed_rows": list(self.healed_rows),
            "remaining_rows": list(self.remaining_rows),
            "committed_windows_checked": self.committed_windows_checked,
            "degraded_path": self.degraded_path,
            "healed_path": self.healed_path,
        }


def heal_mid_upgrade_degraded_organs(
    *,
    ops_dir: Path | str | None = None,
    journal_path: Path | str | None = None,
    journal: RollbackJournal | None = None,
    degraded_path: Path | str | None = None,
    healed_path: Path | str | None = None,
    grace_seconds: float = 0.0,
    module_finder: Callable[[str], Any] | None = None,
) -> MidUpgradeHealResult:
    """Archive mid-upgrade ``ModuleNotFoundError`` rows verified importable now.

    Only rows whose timestamp falls inside a committed upgrade window from
    :class:`RollbackJournal` (``STAGING -> ... -> COMMITTED``), whose
    ``error_type`` is ``"ModuleNotFoundError"``, and whose extracted module name
    resolves via ``importlib.util.find_spec`` are archived to
    ``degraded_organs.healed.jsonl``. Everything else stays loud in
    ``degraded_organs.jsonl``.
    """
    if grace_seconds < 0:
        raise ValueError(f"grace_seconds must be >= 0, got {grace_seconds!r}")
    grace = timedelta(seconds=float(grace_seconds))

    ops_path = Path(ops_dir) if ops_dir is not None else None
    resolved_degraded = (
        Path(degraded_path)
        if degraded_path is not None
        else (ops_path / DEGRADED_ORGANS_FILENAME if ops_path is not None else None)
    )
    resolved_healed = (
        Path(healed_path)
        if healed_path is not None
        else (ops_path / HEALED_ORGANS_FILENAME if ops_path is not None else None)
    )
    if resolved_degraded is None or resolved_healed is None:
        raise ValueError("Provide ops_dir or both degraded_path and healed_path")

    resolved_journal: RollbackJournal | None
    if journal is not None:
        resolved_journal = journal
    elif journal_path is not None:
        resolved_journal = RollbackJournal(journal_path)
    elif ops_path is not None:
        resolved_journal = RollbackJournal(ops_path / DEFAULT_ROLLBACK_JOURNAL_FILENAME)
    else:
        resolved_journal = None

    windows = resolved_journal.committed_windows() if resolved_journal is not None else []
    result = MidUpgradeHealResult(
        committed_windows_checked=len(windows),
        degraded_path=str(resolved_degraded),
        healed_path=str(resolved_healed),
    )

    if not resolved_degraded.is_file():
        return result

    raw_text = resolved_degraded.read_text(encoding="utf-8", errors="replace")
    healed_rows: list[dict[str, Any]] = []
    remaining_rows: list[dict[str, Any]] = []
    remaining_lines: list[str] = []
    unparseable_count = 0

    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            remaining_lines.append(stripped)
            unparseable_count += 1
            continue
        if not isinstance(parsed, dict):
            remaining_lines.append(stripped)
            unparseable_count += 1
            continue

        row_ts = _extract_row_timestamp(parsed)
        error_type = str(parsed.get("error_type") or "")
        window_meta = (
            _in_any_window(row_ts, windows, grace)
            if (windows and row_ts is not None)
            else None
        )

        if error_type == "ModuleNotFoundError" and window_meta is not None:
            module_name = extract_missing_module(parsed)
            if module_name is not None and is_module_importable(
                module_name, finder=module_finder
            ):
                archived = dict(parsed)
                archived["healed_utc"] = _utc_now_iso()
                archived["heal_reason"] = "mid_upgrade_module_now_importable"
                archived["verified_module"] = module_name
                archived["upgrade_window"] = {
                    "start_timestamp": window_meta.get("start_timestamp"),
                    "end_timestamp": window_meta.get("end_timestamp"),
                    "from_version": window_meta.get("from_version"),
                    "to_version": window_meta.get("to_version"),
                }
                healed_rows.append(archived)
                continue

        remaining_rows.append(parsed)
        remaining_lines.append(stripped)

    if healed_rows:
        # Append archive BEFORE rewriting active file so a crash never drops rows.
        _atomic_append_jsonl(resolved_healed, healed_rows)
        _atomic_write_lines(resolved_degraded, remaining_lines)

    result.healed_rows = healed_rows
    result.remaining_rows = remaining_rows
    result.healed_count = len(healed_rows)
    result.remaining_count = len(remaining_rows) + unparseable_count
    result.remaining_real_errors = result.remaining_count
    return result
