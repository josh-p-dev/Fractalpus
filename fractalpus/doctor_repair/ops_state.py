"""Fault handler 4: ``.ops/fractalpus.lock.json`` & ``.ops/CURRENT.md`` schema and sync drift."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair.models import FaultFinding, RepairAction, SafetySkip
from fractalpus.doctor_repair.quarantine import quarantine_file

LOCK_SCHEMA_VERSION = "1.0"


def _resolve_plugin_version() -> str:
    try:
        from fractalpus import __version__

        if isinstance(__version__, str) and __version__.strip():
            return __version__.strip()
    except (ImportError, AttributeError):
        return "0.0.0"
    return "0.0.0"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _contains_non_finite_number(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_contains_non_finite_number(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_non_finite_number(item) for item in value)
    return False


def _strip_non_finite(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_non_finite(v)
            for k, v in value.items()
            if not (isinstance(v, float) and not math.isfinite(v))
        }
    if isinstance(value, list):
        return [
            _strip_non_finite(item)
            for item in value
            if not (isinstance(item, float) and not math.isfinite(item))
        ]
    if isinstance(value, tuple):
        return tuple(
            _strip_non_finite(item)
            for item in value
            if not (isinstance(item, float) and not math.isfinite(item))
        )
    return value


def _build_valid_lock_payload(existing: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = _strip_non_finite(dict(existing)) if isinstance(existing, dict) else {}
    payload["schema_version"] = LOCK_SCHEMA_VERSION
    payload["plugin_version"] = _resolve_plugin_version()
    payload["updated_at"] = _utc_iso()
    return payload


def _build_current_md_template(plugin_version: str) -> str:
    ts = _utc_iso()
    return (
        "# Current State\n\n"
        f"- **Status:** healthy (rebuilt by `fractalpus doctor --fix`)\n"
        f"- **Plugin Version:** `{plugin_version}`\n"
        f"- **Synced At:** `{ts}`\n"
    )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def scan_and_repair_ops_state(
    repo_root: Path,
    *,
    quarantine_ts: str,
    dry_run: bool = False,
) -> tuple[
    list[FaultFinding],
    list[RepairAction],
    list[SafetySkip],
    list[dict[str, str]],
]:
    """Detect and repair ``.ops/fractalpus.lock.json`` and ``.ops/CURRENT.md`` drift.

    Quarantines corrupt/drifted files to ``.ops/quarantine/<ts>/`` before writing
    schema-compliant state. Never touches user source code outside ``.ops/``.
    """
    ops_dir = repo_root / ".ops"
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []
    quarantined: list[dict[str, str]] = []

    plugin_version = _resolve_plugin_version()

    # 1. .ops/fractalpus.lock.json
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_rel = ".ops/fractalpus.lock.json"
    lock_needs_repair = False
    lock_corrupt = False
    lock_existing_dict: dict[str, Any] | None = None
    lock_reason = ""

    if not lock_path.exists():
        lock_needs_repair = True
        lock_reason = "Missing .ops/fractalpus.lock.json."
    else:
        try:
            raw_bytes = lock_path.read_bytes()
            if b"\x00" in raw_bytes:
                lock_needs_repair = True
                lock_corrupt = True
                lock_reason = ".ops/fractalpus.lock.json contains null bytes (binary corruption)."
            else:
                raw = raw_bytes.decode("utf-8-sig")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    lock_needs_repair = True
                    lock_corrupt = True
                    lock_reason = ".ops/fractalpus.lock.json root must be a JSON object."
                elif _contains_non_finite_number(parsed):
                    lock_needs_repair = True
                    lock_corrupt = True
                    lock_reason = ".ops/fractalpus.lock.json contains non-finite numeric values (NaN/Infinity)."
                else:
                    lock_existing_dict = parsed
                    invalid_keys = [
                        k
                        for k in ("schema_version", "plugin_version", "updated_at")
                        if not (isinstance(parsed.get(k), str) and parsed[k].strip())
                    ]
                    if invalid_keys:
                        lock_needs_repair = True
                        lock_corrupt = True
                        lock_reason = (
                            ".ops/fractalpus.lock.json missing or invalid required string keys: "
                            f"{', '.join(invalid_keys)}."
                        )
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
            lock_needs_repair = True
            lock_corrupt = True
            lock_reason = f"Corrupt .ops/fractalpus.lock.json: {exc}"

    if lock_needs_repair:
        findings.append(
            FaultFinding(
                category="ops_state",
                code="ops_lock_drift",
                path=lock_rel,
                detail=lock_reason,
                severity="error" if lock_corrupt else "warn",
                safe_to_repair=True,
            )
        )
        q_rel: str | None = None
        if lock_path.is_file():
            q_dest = quarantine_file(ops_dir, lock_path, timestamp=quarantine_ts, dry_run=dry_run)
            q_rel = str(q_dest.relative_to(repo_root)).replace("\\", "/")
            quarantined.append(
                {
                    "original": lock_rel,
                    "quarantined": q_rel,
                    "reason": "ops_lock_drift",
                }
            )
        applied = False
        if not dry_run:
            payload = _build_valid_lock_payload(lock_existing_dict)
            _atomic_write_text(lock_path, json.dumps(payload, indent=2, allow_nan=False) + "\n")
            applied = True
        repairs.append(
            RepairAction(
                category="ops_state",
                code="ops_lock_drift",
                path=lock_rel,
                action="rebuild_ops_lock_json",
                detail=lock_reason,
                applied=applied,
                quarantined_to=q_rel,
            )
        )

    # 2. .ops/CURRENT.md
    current_path = ops_dir / "CURRENT.md"
    current_rel = ".ops/CURRENT.md"
    current_needs_repair = False
    current_corrupt = False
    current_reason = ""

    if not current_path.exists():
        current_needs_repair = True
        current_reason = "Missing .ops/CURRENT.md."
    else:
        try:
            raw_bytes = current_path.read_bytes()
            if b"\x00" in raw_bytes:
                current_needs_repair = True
                current_corrupt = True
                current_reason = ".ops/CURRENT.md contains null bytes (binary corruption)."
            else:
                text = raw_bytes.decode("utf-8")
                if not text.strip():
                    current_needs_repair = True
                    current_reason = ".ops/CURRENT.md is empty."
                elif not any(line.lstrip().startswith("#") for line in text.splitlines()):
                    current_needs_repair = True
                    current_reason = ".ops/CURRENT.md is missing a markdown heading."
        except UnicodeDecodeError as exc:
            current_needs_repair = True
            current_corrupt = True
            current_reason = f".ops/CURRENT.md is not valid UTF-8: {exc}"

    if current_needs_repair:
        findings.append(
            FaultFinding(
                category="ops_state",
                code="ops_current_md_drift",
                path=current_rel,
                detail=current_reason,
                severity="error" if current_corrupt else "warn",
                safe_to_repair=True,
            )
        )
        q_rel = None
        if current_path.is_file():
            q_dest = quarantine_file(ops_dir, current_path, timestamp=quarantine_ts, dry_run=dry_run)
            q_rel = str(q_dest.relative_to(repo_root)).replace("\\", "/")
            quarantined.append(
                {
                    "original": current_rel,
                    "quarantined": q_rel,
                    "reason": "ops_current_md_drift",
                }
            )
        applied = False
        if not dry_run:
            _atomic_write_text(current_path, _build_current_md_template(plugin_version))
            applied = True
        repairs.append(
            RepairAction(
                category="ops_state",
                code="ops_current_md_drift",
                path=current_rel,
                action="rebuild_ops_current_md",
                detail=current_reason,
                applied=applied,
                quarantined_to=q_rel,
            )
        )

    return findings, repairs, skips, quarantined
