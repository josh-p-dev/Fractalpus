"""Trigger D: Read-only retirement and staleness auditor.

Scans markdown Expiry markers, graveyard entries, and SmartScript activity
without mutating tracked repository files. Writes deduplicated retirement
candidates to `<ops_dir>/rsi/retire_queue.jsonl` and optional unified diff
patch proposals under `<ops_dir>/rsi/retire_patches/`.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ._io import (
    append_jsonl_locked,
    atomic_write_text,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)
from .events import emit_event

EXPIRY_RE = re.compile(r"\bExpiry:\s*(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_TRACKED_DIR_NAMES = frozenset({"hooks", "fractalpus", "pcp", ".github"})
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _parse_now_utc(now_utc: str | None) -> datetime:
    if not now_utc:
        return datetime.now(timezone.utc)
    raw = now_utc.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    try:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        m = ISO_DATE_RE.match(s)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_output_paths(
    repo_root: Path,
    ops_dir: Path,
    patch_out_dir: Path | str | None,
) -> tuple[Path, Path]:
    raw_ops_parts = ops_dir.parts
    if ".." in raw_ops_parts:
        raise ValueError(f"unsafe_output_path: traversal in ops_dir '{ops_dir}'")

    resolved_repo = repo_root.resolve()
    resolved_ops = ops_dir.resolve()
    rsi_dir = (resolved_ops / "rsi").resolve()
    if not _is_relative_to(rsi_dir, resolved_ops):
        raise ValueError(f"unsafe_output_path: rsi_dir escapes ops_dir '{rsi_dir}'")

    queue_path = (rsi_dir / "retire_queue.jsonl").resolve()
    if not _is_relative_to(queue_path, rsi_dir):
        raise ValueError(f"unsafe_output_path: queue_path escapes rsi_dir '{queue_path}'")

    if patch_out_dir is None:
        patches_dir = (rsi_dir / "retire_patches").resolve()
    else:
        raw_patch = Path(patch_out_dir)
        if ".." in raw_patch.parts:
            raise ValueError(
                f"unsafe_output_path: traversal in patch_out_dir '{patch_out_dir}'"
            )
        patches_dir = raw_patch.resolve()
        if not _is_relative_to(patches_dir, resolved_ops):
            raise ValueError(
                f"unsafe_output_path: patch_out_dir '{patches_dir}' escapes ops_dir '{resolved_ops}'"
            )

    for tracked in _TRACKED_DIR_NAMES:
        tracked_dir = (resolved_repo / tracked).resolve()
        if _is_relative_to(patches_dir, tracked_dir):
            raise ValueError(
                f"unsafe_output_path: patch_out_dir '{patches_dir}' is inside tracked dir '{tracked_dir}'"
            )

    return queue_path, patches_dir


def _candidate_id(kind: str, target: str, detail: str) -> str:
    digest = sha256_canonical_json({"kind": kind, "target": target, "detail": detail})[:12]
    safe_kind = _SAFE_ID_RE.sub("-", kind).strip("-") or "cand"
    return f"{safe_kind}-{digest}"


def _scan_markdown_file(
    path: Path,
    repo_root: Path,
    now_date: Any,
    candidates: list[dict[str, Any]],
) -> None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return

    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()

    lines = text.splitlines()
    for lineno, line in enumerate(lines, start=1):
        match = EXPIRY_RE.search(line)
        if not match:
            continue
        date_str = match.group(1)
        try:
            expiry_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if expiry_date < now_date:
            cid = _candidate_id("expired_rule", rel, f"{lineno}:{date_str}")
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "expired_rule",
                    "target": rel,
                    "line": lineno,
                    "expiry_date": date_str,
                    "reason": f"Expiry {date_str} passed before {now_date.isoformat()}",
                    "excerpt": line.strip()[:240],
                }
            )


def _scan_graveyard(
    ops_dir: Path,
    now_date: Any,
    candidates: list[dict[str, Any]],
) -> None:
    gy_path = ops_dir / "graveyard.jsonl"
    if not gy_path.is_file():
        return
    records = read_jsonl_safe(gy_path)
    for idx, rec in enumerate(records):
        status = str(rec.get("status") or "").strip().lower()
        if status in {"retired", "archived", "deleted"}:
            continue
        rec_id = str(rec.get("id") or rec.get("scar_id") or f"row-{idx}")
        expiry_val = rec.get("expiry") or rec.get("valid_to")
        date_str: str | None = None
        if isinstance(expiry_val, str) and expiry_val.strip():
            dt = _parse_date(expiry_val)
            if dt is not None:
                date_str = dt.date().isoformat()
        if date_str is None:
            reason_blob = " ".join(
                str(rec.get(k) or "") for k in ("reason", "summary", "rule", "notes")
            )
            m = EXPIRY_RE.search(reason_blob)
            if m:
                date_str = m.group(1)
        if not date_str:
            continue
        try:
            expiry_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if expiry_date < now_date:
            cid = _candidate_id("expired_graveyard", rec_id, date_str)
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "expired_graveyard",
                    "target": f"graveyard.jsonl#{rec_id}",
                    "expiry_date": date_str,
                    "reason": f"Graveyard entry expired on {date_str}",
                    "excerpt": str(rec.get("reason") or rec.get("summary") or "")[:240],
                }
            )


def _load_smartscript_last_receipt(ops_dir: Path) -> dict[str, datetime]:
    receipts_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    last_seen: dict[str, datetime] = {}
    if not receipts_path.is_file():
        return last_seen
    for rec in read_jsonl_safe(receipts_path):
        script_id = str(
            rec.get("script_id")
            or rec.get("smartscript_id")
            or rec.get("skill_id")
            or rec.get("name")
            or rec.get("script")
            or ""
        ).strip()
        if not script_id:
            continue
        ts_raw = (
            rec.get("ts_utc")
            or rec.get("timestamp_utc")
            or rec.get("timestamp")
            or rec.get("ts")
        )
        dt = _parse_date(ts_raw)
        if dt is None:
            continue
        prev = last_seen.get(script_id)
        if prev is None or dt > prev:
            last_seen[script_id] = dt
    return last_seen


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(loaded, dict):
            return loaded
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _scan_smartscripts(
    ops_dir: Path,
    now_dt: datetime,
    stale_days: int,
    candidates: list[dict[str, Any]],
) -> None:
    ss_dir = ops_dir / "smartscripts"
    if not ss_dir.is_dir():
        return
    last_receipts = _load_smartscript_last_receipt(ops_dir)
    cutoff = now_dt - timedelta(days=max(0, int(stale_days)))
    ts_keys = ("updated_utc", "compiled_utc", "compiled_at_utc", "created_utc", "ts_utc")

    try:
        entries = sorted(ss_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return

    for sub in entries:
        if not sub.is_dir():
            continue
        active_file = sub / "active.json"
        manifests = sorted(sub.glob("*.manifest.json"))
        meta_path: Path | None = active_file if active_file.is_file() else (manifests[0] if manifests else None)
        if meta_path is None:
            continue

        meta = _read_json_dict(meta_path)
        manifest_meta: dict[str, Any] = {}
        if meta_path == active_file and manifests:
            active_ver = meta.get("active_version")
            preferred = sub / f"v{active_ver}.manifest.json" if active_ver is not None else None
            fallback_manifest = preferred if (preferred is not None and preferred.is_file()) else manifests[0]
            manifest_meta = _read_json_dict(fallback_manifest)

        script_id = str(
            meta.get("script_id")
            or meta.get("skill_id")
            or meta.get("name")
            or manifest_meta.get("script_id")
            or manifest_meta.get("skill_id")
            or manifest_meta.get("name")
            or sub.name
        ).strip()
        last_dt = last_receipts.get(script_id) or last_receipts.get(sub.name)
        if last_dt is None:
            for source_meta in (meta, manifest_meta):
                for ts_key in ts_keys:
                    dt = _parse_date(source_meta.get(ts_key))
                    if dt is not None:
                        last_dt = dt
                        break
                if last_dt is not None:
                    break

        if last_dt is not None and last_dt < cutoff:
            age_days = (now_dt - last_dt).days
            cid = _candidate_id("stale_smartscript", script_id, last_dt.date().isoformat())
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "stale_smartscript",
                    "target": f"smartscripts/{sub.name}",
                    "script_id": script_id,
                    "last_activity_utc": last_dt.isoformat(),
                    "age_days": age_days,
                    "reason": f"No SmartScript activity for {age_days} days (threshold={stale_days})",
                }
            )


def _build_patch_proposal(repo_root: Path, candidate: dict[str, Any]) -> str:
    kind = candidate.get("kind", "")
    target = str(candidate.get("target", ""))
    reason = str(candidate.get("reason", ""))

    if kind == "expired_rule":
        fpath = repo_root / target
        if fpath.is_file():
            try:
                orig_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                lineno = int(candidate.get("line") or 0)
                if 1 <= lineno <= len(orig_lines):
                    new_lines = list(orig_lines)
                    del new_lines[lineno - 1]
                    diff = "".join(
                        difflib.unified_diff(
                            orig_lines,
                            new_lines,
                            fromfile=f"a/{target}",
                            tofile=f"b/{target}",
                        )
                    )
                    if diff:
                        return f"# Retirement Proposal: {candidate['candidate_id']}\n# Reason: {reason}\n{diff}"
            except OSError:
                pass

    before = [f"target: {target}\n", "status: active\n"]
    after = [f"target: {target}\n", "status: retired\n", f"reason: {reason}\n"]
    diff = "".join(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{target}",
            tofile=f"b/{target}",
        )
    )
    return f"# Retirement Proposal: {candidate['candidate_id']}\n# Reason: {reason}\n{diff}"


def audit_retirements(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    emit_patches: bool = False,
    dry_run: bool = False,
    stale_days: int = 30,
    now_utc: str | None = None,
    patch_out_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Audit expired rules, graveyard entries, and stale SmartScripts."""
    repo_path = Path(repo_root)
    ops_path = Path(ops_dir)
    queue_path, patches_dir = _validate_output_paths(repo_path, ops_path, patch_out_dir)

    now_dt = _parse_now_utc(now_utc)
    now_date = now_dt.date()
    candidates: list[dict[str, Any]] = []

    pcp_dir = repo_path / "pcp"
    if pcp_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(pcp_dir):
            for fname in sorted(filenames):
                if fname.endswith(".md"):
                    _scan_markdown_file(Path(dirpath) / fname, repo_path, now_date, candidates)

    agents_md = repo_path / "AGENTS.md"
    if agents_md.is_file():
        _scan_markdown_file(agents_md, repo_path, now_date, candidates)

    _scan_graveyard(ops_path, now_date, candidates)
    _scan_smartscripts(ops_path, now_dt, stale_days, candidates)

    expired_count = sum(
        1 for c in candidates if c.get("kind") in {"expired_rule", "expired_graveyard"}
    )
    stale_smartscripts_count = sum(
        1 for c in candidates if c.get("kind") == "stale_smartscript"
    )
    patches_written: list[str] = []

    if not dry_run:
        for cand in candidates:
            record = dict(cand)
            record["schema_version"] = "1.0"
            record["ts_utc"] = now_dt.isoformat()
            inserted = append_jsonl_locked(
                queue_path,
                record,
                idempotency_key=str(cand["idempotency_key"]),
            )
            if emit_patches:
                patch_path = (patches_dir / f"{cand['candidate_id']}.patch").resolve()
                if not _is_relative_to(patch_path, patches_dir):
                    raise ValueError(
                        f"unsafe_output_path: patch path escapes patches_dir '{patch_path}'"
                    )
                patch_text = _build_patch_proposal(repo_path, cand)
                atomic_write_text(patch_path, patch_text)
                patches_written.append(str(patch_path))
            if inserted:
                try:
                    emit_event(
                        ops_path,
                        "rsi.retire_candidate_found",
                        source="rsi.retire",
                        payload={
                            "candidate_id": cand["candidate_id"],
                            "kind": cand["kind"],
                            "target": cand["target"],
                            "reason": cand["reason"],
                        },
                        idempotency_key=f"event:{cand['idempotency_key']}",
                    )
                except Exception:
                    pass

    return {
        "schema_version": "1.0",
        "ts_utc": utc_now_iso() if not now_utc else now_dt.isoformat(),
        "expired_count": expired_count,
        "stale_smartscripts_count": stale_smartscripts_count,
        "candidates": candidates,
        "patches_written": patches_written,
        "queue_path": str(queue_path),
        "dry_run": bool(dry_run),
    }
