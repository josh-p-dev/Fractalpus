"""Doctor cell: expired leases and heterarchy/receipt JSONL audit checks.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any

from ._common import (
    _atomic_write_json,
    _make_check,
    _parse_iso,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _utc_now,
)


def normalize_crlf_receipts(repo_root: Path | str, *, dry_run: bool = True) -> dict[str, Any]:
    """Detect (and optionally normalize to LF) CRLF in canonical ``.ops/`` JSONL receipts."""
    root = Path(repo_root)
    ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)(root)
    scanned_files: list[str] = []
    crlf_files: list[str] = []
    normalized_files: list[str] = []
    errors: dict[str, str] = {}

    if not ops_dir.is_dir():
        return {
            "ops_dir": str(ops_dir),
            "dry_run": bool(dry_run),
            "scanned_files": scanned_files,
            "crlf_files": crlf_files,
            "normalized_files": normalized_files,
            "errors": errors,
        }

    candidates: list[Path] = [
        ops_dir / "jev_receipts.jsonl",
        ops_dir / "ghost_hands_outcomes.jsonl",
        ops_dir / "ghost_hands_outcomes.jsonl",
        *sorted(ops_dir.glob("heterarchy*.jsonl")),
    ]
    leases_dir = ops_dir / "leases"
    if leases_dir.is_dir():
        candidates.extend(sorted(leases_dir.glob("*.jsonl")))

    unique_existing: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        if not p.is_file():
            continue
        try:
            canon = os.path.normcase(str(p.resolve()))
        except OSError:
            canon = os.path.normcase(str(p))
        if canon in seen:
            continue
        seen.add(canon)
        unique_existing.append(p)
    unique_existing.sort(key=lambda item: str(item))

    for path in unique_existing:
        spath = str(path)
        scanned_files.append(spath)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors[spath] = str(exc)
            continue
        if b"\r\n" not in raw:
            continue
        crlf_files.append(spath)
        if dry_run:
            continue
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tf:
                tmp_path = tf.name
                tf.write(raw.replace(b"\r\n", b"\n"))
            os.replace(tmp_path, path)
            tmp_path = None
            normalized_files.append(spath)
        except OSError as exc:
            errors[spath] = str(exc)
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return {
        "ops_dir": str(ops_dir),
        "dry_run": bool(dry_run),
        "scanned_files": scanned_files,
        "crlf_files": crlf_files,
        "normalized_files": normalized_files,
        "errors": errors,
    }


def _check_lease_ops_expired(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lease.ops_expired"
    leases_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)(repo_root) / "leases"
    if not leases_dir.is_dir():
        return _make_check(cid, severity="WARN", status="ok", symptom="No .ops/leases directory present.")

    now = _resolve_attr("_utc_now", _utc_now)()
    expired: list[tuple[Path, dict[str, Any]]] = []
    active_count = 0
    for path in sorted(leases_dir.glob("*.json")):
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if data.get("status") != "active":
            continue
        exp = _parse_iso(str(data.get("expires_at", "")))
        if exp is not None and exp <= now:
            expired.append((path, data))
        else:
            active_count += 1

    if not expired:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=f"No expired active leases ({active_count} active).",
            evidence={"active_count": active_count},
        )

    if ctx["apply_fix"]:
        fixed_ids: list[str] = []
        for path, data in expired:
            updated = dict(data)
            updated["status"] = "expired"
            updated["expired_at"] = now.isoformat().replace("+00:00", "Z")
            try:
                _atomic_write_json(path, updated)
                fixed_ids.append(str(data.get("lease_id") or path.stem))
            except OSError:
                continue
        if len(fixed_ids) == len(expired):
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Marked {len(fixed_ids)} expired lease(s) as expired.",
                root_cause="Lease passed expires_at while status remained active.",
                evidence={"fixed_leases": fixed_ids, "active_count": active_count},
            )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Found {len(expired)} expired active lease(s).",
        root_cause="Lease passed expires_at while status remained active.",
        evidence={"expired_leases": [p.name for p, _ in expired], "active_count": active_count},
        remediation="fractalpus doctor --fix --check lease.ops_expired",
    )


def _check_lease_heterarchy_audit(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lease.heterarchy_audit"
    ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)(repo_root)
    normalize_fn = _resolve_attr("normalize_crlf_receipts", normalize_crlf_receipts)
    if not ops_dir.is_dir():
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="No .ops directory to audit.",
            evidence={"crlf_receipts": normalize_fn(repo_root, dry_run=True)},
        )

    crlf_res = normalize_fn(repo_root, dry_run=not ctx["apply_fix"])

    files = sorted(ops_dir.glob("heterarchy*.jsonl"))
    leases_dir = ops_dir / "leases"
    if leases_dir.is_dir():
        files.extend(sorted(leases_dir.glob("*.jsonl")))

    if not files:
        if ctx["apply_fix"] and crlf_res["normalized_files"]:
            return _make_check(
                cid,
                severity="INFO",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=(
                    f"Normalized CRLF line endings in {len(crlf_res['normalized_files'])} receipt JSONL file(s)."
                ),
                root_cause="Receipt JSONL files contained Windows CRLF line endings.",
                evidence={"files": [], "total_lines": 0, "bad_lines": 0, "crlf_receipts": crlf_res},
            )
        if not ctx["apply_fix"] and crlf_res["crlf_files"]:
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                fixable=True,
                fixed=False,
                symptom=(
                    "No heterarchy/lease JSONL logs found; "
                    f"{len(crlf_res['crlf_files'])} receipt JSONL file(s) contain CRLF line endings."
                ),
                root_cause="Receipt JSONL files contain Windows CRLF line endings.",
                evidence={"files": [], "total_lines": 0, "bad_lines": 0, "crlf_receipts": crlf_res},
                remediation="fractalpus doctor --fix --check lease.heterarchy_audit",
            )
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="No heterarchy/lease JSONL logs found.",
            evidence={"crlf_receipts": crlf_res},
        )

    total_lines = 0
    bad_lines = 0
    for path in files:
        try:
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                total_lines += 1
                try:
                    json.loads(stripped)
                except ValueError:
                    bad_lines += 1
        except OSError:
            continue

    ev = {
        "files": [p.name for p in files],
        "total_lines": total_lines,
        "bad_lines": bad_lines,
        "crlf_receipts": crlf_res,
    }
    if ctx["apply_fix"] and crlf_res["normalized_files"]:
        return _make_check(
            cid,
            severity="INFO",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=(
                f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed; "
                f"normalized CRLF in {len(crlf_res['normalized_files'])} receipt file(s)."
            ),
            root_cause="Receipt JSONL files contained Windows CRLF line endings.",
            evidence=ev,
        )
    if not ctx["apply_fix"] and crlf_res["crlf_files"]:
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            fixable=True,
            fixed=False,
            symptom=(
                f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed; "
                f"{len(crlf_res['crlf_files'])} receipt JSONL file(s) contain CRLF line endings."
            ),
            root_cause="Receipt JSONL files contain Windows CRLF line endings.",
            evidence=ev,
            remediation="fractalpus doctor --fix --check lease.heterarchy_audit",
        )

    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom=f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed.",
        evidence=ev,
    )


CELL_CHECKS = {
    "lease.ops_expired": _check_lease_ops_expired,
    "lease.heterarchy_audit": _check_lease_heterarchy_audit,
}
