"""Post-upgrade degraded-organ alarm reconciler.

Archives stale ``ModuleNotFoundError`` rows from ``<ops_dir>/degraded_organs.jsonl``
when the referenced module is now verified importable via ``importlib.util.find_spec``,
while preserving genuinely broken, non-import, and malformed rows verbatim.

Pure Python 3.10+ stdlib. Zero hardcoded host paths. Zero blind truncation.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.shelfware_false_positive_guard import (
    FalsePositiveGuardReport,
    OrganProbeEvidence,
    evaluate_degraded_organ_false_positives,
)

DEGRADED_ORGANS_LOG = "degraded_organs.jsonl"
DEGRADED_ORGANS_RESOLVED_LOG = "degraded_organs.resolved.jsonl"
RESOLUTION_REASON_IMPORTABLE = "module_importable_find_spec"

_NO_MODULE_PATTERN = re.compile(
    r"""No module named ['"]([A-Za-z_][A-Za-z0-9_.]*)['"]"""
)
_ERROR_FIELDS: tuple[str, ...] = ("error", "message", "reason")


@dataclass(frozen=True)
class DegradedOrganReconcileResult:
    """Receipt returned by :func:`reconcile_degraded_organs`."""

    resolved_count: int
    remaining_count: int
    resolved_modules: list[str] = field(default_factory=list)
    log_path: str = ""
    resolved_path: str = ""
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this reconciliation receipt to a JSON-friendly dictionary."""
        return {
            "resolved_count": self.resolved_count,
            "remaining_count": self.remaining_count,
            "resolved_modules": list(self.resolved_modules),
            "log_path": self.log_path,
            "resolved_path": self.resolved_path,
            "dry_run": self.dry_run,
        }


def _extract_error_text(entry: dict[str, Any]) -> str:
    for key in _ERROR_FIELDS:
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _extract_missing_module(error_text: str) -> str | None:
    if not error_text:
        return None
    match = _NO_MODULE_PATTERN.search(error_text)
    if not match:
        return None
    return match.group(1)


def _is_module_importable(module_name: str, cache: dict[str, bool]) -> bool:
    if module_name in cache:
        return cache[module_name]
    try:
        spec = importlib.util.find_spec(module_name)
        importable = spec is not None
    except (ModuleNotFoundError, ValueError, ImportError):
        importable = False
    cache[module_name] = importable
    return importable


def _atomic_write_lines(target: Path, lines: list[str]) -> None:
    """Atomically replace ``target`` via a sibling temp file and ``os.replace``."""
    payload = "".join(f"{line}\n" for line in lines)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def reconcile_degraded_organs(
    ops_dir: Path | str,
    *,
    dry_run: bool = False,
) -> DegradedOrganReconcileResult:
    """Reconcile stale ``ModuleNotFoundError`` entries in ``degraded_organs.jsonl``.

    Any row whose error matches ``No module named '<mod>'`` (single or double
    quotes) and whose module is now found via ``importlib.util.find_spec`` is
    appended to ``degraded_organs.resolved.jsonl`` with resolution receipt
    fields (``resolved_at_utc``, ``resolved_module``, ``resolution_reason``)
    and removed atomically from ``degraded_organs.jsonl``.

    Malformed JSON lines, non-dict JSON rows, non-import errors, and rows for
    modules that remain missing are preserved verbatim.
    """
    ops_path = Path(ops_dir)
    log_path = ops_path / DEGRADED_ORGANS_LOG
    resolved_path = ops_path / DEGRADED_ORGANS_RESOLVED_LOG

    if not log_path.is_file():
        return DegradedOrganReconcileResult(
            resolved_count=0,
            remaining_count=0,
            resolved_modules=[],
            log_path=str(log_path),
            resolved_path=str(resolved_path),
            dry_run=dry_run,
        )

    raw_text = log_path.read_text(encoding="utf-8", errors="replace")
    if not raw_text.strip():
        return DegradedOrganReconcileResult(
            resolved_count=0,
            remaining_count=0,
            resolved_modules=[],
            log_path=str(log_path),
            resolved_path=str(resolved_path),
            dry_run=dry_run,
        )

    resolved_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    probe_cache: dict[str, bool] = {}
    resolved_rows: list[dict[str, Any]] = []
    remaining_lines: list[str] = []
    resolved_modules_set: set[str] = set()

    for raw_line in raw_text.splitlines():
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            remaining_lines.append(raw_line)
            continue

        if not isinstance(entry, dict):
            remaining_lines.append(raw_line)
            continue

        error_text = _extract_error_text(entry)
        module_name = _extract_missing_module(error_text)
        if module_name is None or not _is_module_importable(module_name, probe_cache):
            remaining_lines.append(raw_line)
            continue

        archived = dict(entry)
        archived["resolved_at_utc"] = resolved_at_utc
        archived["resolved_module"] = module_name
        archived["resolution_reason"] = RESOLUTION_REASON_IMPORTABLE
        resolved_rows.append(archived)
        resolved_modules_set.add(module_name)

    resolved_count = len(resolved_rows)
    remaining_count = len(remaining_lines)
    resolved_modules = sorted(resolved_modules_set)

    if not dry_run and resolved_count > 0:
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        with resolved_path.open("a", encoding="utf-8", newline="\n") as fh:
            for row in resolved_rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _atomic_write_lines(log_path, remaining_lines)

    return DegradedOrganReconcileResult(
        resolved_count=resolved_count,
        remaining_count=remaining_count,
        resolved_modules=resolved_modules,
        log_path=str(log_path),
        resolved_path=str(resolved_path),
        dry_run=dry_run,
    )


def audit_degraded_organ_false_positives(
    ops_dir: Path | str,
    *,
    probe_evidence: dict[str, OrganProbeEvidence] | None = None,
    run_live_probe: bool = True,
) -> FalsePositiveGuardReport:
    """Evaluate ``degraded_organs.jsonl`` rows via the false-positive guard.

    Each JSON object row is normalized into an alert dict (extracting any
    referenced ``No module named '<mod>'`` module path when ``module_path`` is
    not explicitly present) and passed to
    :func:`evaluate_degraded_organ_false_positives`.
    """
    log_path = Path(ops_dir) / DEGRADED_ORGANS_LOG
    if not log_path.is_file():
        return evaluate_degraded_organ_false_positives(
            [],
            probe_evidence=probe_evidence,
            run_live_probe=run_live_probe,
        )

    raw_text = log_path.read_text(encoding="utf-8", errors="replace")
    alerts: list[dict[str, Any]] = []
    for raw_line in raw_text.splitlines():
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue

        error_text = _extract_error_text(entry)
        module_path = str(
            entry.get("module_path")
            or entry.get("module")
            or _extract_missing_module(error_text)
            or ""
        ).strip()
        organ_id = str(
            entry.get("organ_id") or entry.get("organ") or module_path or "unknown"
        ).strip()
        raw_callable = entry.get("callable_name") or entry.get("callable")
        callable_name = (
            str(raw_callable).strip()
            if isinstance(raw_callable, str) and raw_callable.strip()
            else None
        )
        alerts.append(
            {
                "organ_id": organ_id,
                "module_path": module_path,
                "callable_name": callable_name,
                "reported_degraded": True,
                "reported_reason": error_text,
            }
        )

    return evaluate_degraded_organ_false_positives(
        alerts,
        probe_evidence=probe_evidence,
        run_live_probe=run_live_probe,
    )


__all__ = [
    "DEGRADED_ORGANS_LOG",
    "DEGRADED_ORGANS_RESOLVED_LOG",
    "RESOLUTION_REASON_IMPORTABLE",
    "DegradedOrganReconcileResult",
    "audit_degraded_organ_false_positives",
    "reconcile_degraded_organs",
]
