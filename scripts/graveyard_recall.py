#!/usr/bin/env python3
"""Read-only graveyard and Astra scar recall helper.

Loads `.ops/graveyard.jsonl` and optional Astra scar packs, materializes
`supersede` and `quarantine` events in memory (never mutating disk), classifies
entries into verified dead ends vs. stale entries, and renders a cited,
budget-bounded `<graveyard_recall>` XML block.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import json
import os
import pathlib
import sys
from typing import Any, Sequence
from xml.sax.saxutils import escape as xml_escape

DEFAULT_MAX_ITEMS = 10
DEFAULT_MAX_CHARS = 2400
GRAVEYARD_JSONL_RELPATH = pathlib.Path(".ops") / "graveyard.jsonl"


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _entry_id(entry: dict[str, Any]) -> str:
    for key in ("id", "scar_id", "target_id", "entry_id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "unknown"


def _entry_text_blob(entry: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "id",
        "scar_id",
        "title",
        "summary",
        "claim",
        "hypothesis",
        "reason",
        "failure_mode",
        "lesson",
        "fix",
        "falsifying_receipt",
        "receipt",
        "tags",
        "topics",
        "keywords",
        "paths",
        "files",
        "file",
        "path",
        "module",
        "component",
    ):
        val = entry.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, list):
            parts.extend(str(item) for item in val if item is not None)
    return " ".join(parts).lower()


def _entry_paths(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("paths", "files", "touched_paths", "affected_paths"):
        val = entry.get(key)
        if isinstance(val, list):
            found.extend(str(item).strip() for item in val if str(item).strip())
        elif isinstance(val, str) and val.strip():
            found.append(val.strip())
    for key in ("path", "file", "source_file"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    return found


def _matches_path_query(entry: dict[str, Any], queries: Sequence[str]) -> bool:
    if not queries:
        return True
    candidate_paths = _entry_paths(entry)
    blob = _entry_text_blob(entry)
    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        q_norm = q.replace("\\", "/")
        q_low = q_norm.lower()
        for cand in candidate_paths:
            cand_norm = cand.replace("\\", "/")
            cand_low = cand_norm.lower()
            if q_low in cand_low or fnmatch.fnmatch(cand_low, q_low) or fnmatch.fnmatch(cand_norm, q_norm):
                return True
        if q_low in blob:
            return True
    return False


def _matches_keyword_query(entry: dict[str, Any], keywords: Sequence[str]) -> bool:
    if not keywords:
        return True
    blob = _entry_text_blob(entry)
    for raw_kw in keywords:
        kw = raw_kw.strip().lower()
        if kw and kw in blob:
            return True
    return False


def _matches_filters(
    entry: dict[str, Any],
    paths: Sequence[str],
    keywords: Sequence[str],
) -> bool:
    has_paths = any(p.strip() for p in paths)
    has_keywords = any(k.strip() for k in keywords)
    if not has_paths and not has_keywords:
        return True
    return _matches_path_query(entry, paths if has_paths else ()) and _matches_keyword_query(
        entry, keywords if has_keywords else ()
    )


def load_graveyard_entries(
    path: pathlib.Path | str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load graveyard JSONL records and materialize supersede/quarantine events.

    Never writes to or modifies disk.
    """
    p = pathlib.Path(path)
    warnings: list[str] = []
    if not p.is_file():
        return ([], [f"missing graveyard file: {path}"])

    records: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    corrupt_count = 0

    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    corrupt_count += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_count += 1
                    continue

                event_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
                if event_type in ("supersede", "superseded"):
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["status"] = "superseded"
                        if _non_empty(obj.get("superseded_by")):
                            target["superseded_by"] = obj.get("superseded_by")
                        elif _non_empty(obj.get("by")):
                            target["superseded_by"] = obj.get("by")
                        else:
                            target["superseded_by"] = f"event@{line_no}"
                    continue

                if event_type in ("quarantine", "quarantined"):
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["quarantined"] = True
                        target["status"] = "quarantined"
                        if _non_empty(obj.get("reason")):
                            target["quarantine_reason"] = obj.get("reason")
                    continue

                entry = dict(obj)
                entry["_source_path"] = str(p)
                entry["_source_line"] = line_no
                records.append(entry)
                rec_id = _entry_id(entry)
                if rec_id != "unknown":
                    by_id[rec_id] = entry
    except OSError as exc:
        warnings.append(f"failed reading graveyard file {path}: {exc}")
        return ([], warnings)

    if corrupt_count:
        warnings.append(f"skipped {corrupt_count} corrupt/non-dict line(s) in {path}")
    return (records, warnings)


def load_astra_scars(
    paths: Sequence[pathlib.Path | str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load optional Astra scar packs from `.jsonl` or `.json` files."""
    scars: list[dict[str, Any]] = []
    warnings: list[str] = []

    for raw_path in paths:
        p = pathlib.Path(raw_path)
        if not p.is_file():
            warnings.append(f"missing scar pack: {raw_path}")
            continue

        suffix = p.suffix.lower()
        corrupt_count = 0

        try:
            if suffix == ".jsonl":
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line_no, raw_line in enumerate(fh, start=1):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, ValueError):
                            corrupt_count += 1
                            continue
                        if not isinstance(obj, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(obj)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = line_no
                        scars.append(rec)
            else:
                text = p.read_text(encoding="utf-8", errors="replace")
                try:
                    payload = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    warnings.append(f"corrupt JSON in scar pack: {raw_path}")
                    continue

                items: list[Any] | None = None
                if isinstance(payload, list):
                    items = payload
                elif isinstance(payload, dict):
                    if isinstance(payload.get("scars"), list):
                        items = payload["scars"]
                    elif isinstance(payload.get("records"), list):
                        items = payload["records"]
                    else:
                        corrupt_count += 1
                else:
                    corrupt_count += 1

                if items is not None:
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(item)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = None
                        rec["_source_index"] = idx
                        scars.append(rec)
        except OSError as exc:
            warnings.append(f"failed reading scar pack {raw_path}: {exc}")
            continue

        if corrupt_count:
            warnings.append(f"skipped {corrupt_count} corrupt/non-dict item(s) in {raw_path}")

    return (scars, warnings)


def classify_graveyard_entry(
    entry: dict[str, Any],
    *,
    now_dt: datetime | None = None,
) -> tuple[str, str]:
    """Classify a graveyard entry as `('verified', 'active')` or `('stale', reason)`."""
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    status = str(entry.get("status") or "").strip().lower()
    if _non_empty(entry.get("superseded_by")) or status == "superseded":
        return ("stale", "superseded")
    if _non_empty(entry.get("invalid_at")):
        return ("stale", "invalidated")
    if entry.get("quarantined") is True or status == "quarantined":
        return ("stale", "quarantined")
    if status == "expired":
        return ("stale", "expired")

    expires_raw = entry.get("expires_utc")
    if _non_empty(expires_raw):
        expires_dt = _parse_utc(expires_raw)
        if expires_dt is not None and expires_dt < now_dt:
            return ("stale", "expired")

    if entry.get("trust_tier") != "receipt_verified" or entry.get("receipt_verified") is False:
        return ("stale", "unverified_note")
    if not _non_empty(entry.get("falsifying_receipt")):
        return ("stale", "missing_receipt")

    return ("verified", "active")


def _resolve_ops_runtime_dir(
    repo_root: pathlib.Path,
    ops_runtime_dir: pathlib.Path | str | None,
) -> pathlib.Path | None:
    if ops_runtime_dir is not None:
        raw = str(ops_runtime_dir).strip()
        return pathlib.Path(raw) if raw else None

    env_val = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_val:
        return pathlib.Path(env_val)

    try:
        try:
            import config_loader  # type: ignore[import-not-found]
        except ImportError:
            scripts_dir = str(repo_root / "scripts")
            inserted = False
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
                inserted = True
            try:
                import config_loader  # type: ignore[import-not-found]
            finally:
                if inserted and scripts_dir in sys.path:
                    sys.path.remove(scripts_dir)

        cfg = None
        for loader_name in ("load_config", "get_config"):
            loader = getattr(config_loader, loader_name, None)
            if callable(loader):
                try:
                    cfg = loader(repo_root)
                except TypeError:
                    cfg = loader()
                break
        if isinstance(cfg, dict):
            raw_dir = None
            if isinstance(cfg.get("paths"), dict):
                raw_dir = cfg["paths"].get("ops_runtime_dir")
            if not raw_dir:
                raw_dir = cfg.get("ops_runtime_dir")
            if not raw_dir and isinstance(cfg.get("ops"), dict):
                raw_dir = cfg["ops"].get("runtime_dir")
            if isinstance(raw_dir, str) and raw_dir.strip():
                return pathlib.Path(raw_dir.strip())
    except Exception:
        return None
    return None


def discover_graveyard_paths(
    repo_root: pathlib.Path | str,
    *,
    ops_runtime_dir: pathlib.Path | str | None = None,
    home_dir: pathlib.Path | str | None = None,
) -> list[pathlib.Path]:
    """Return canonical ordered, deduplicated candidate graveyard JSONL paths."""
    root = pathlib.Path(repo_root)
    runtime_dir = _resolve_ops_runtime_dir(root, ops_runtime_dir)
    home = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()

    raw_candidates: list[pathlib.Path] = [root / GRAVEYARD_JSONL_RELPATH]
    if runtime_dir is not None and str(runtime_dir).strip():
        raw_candidates.append(runtime_dir / GRAVEYARD_JSONL_RELPATH)
        raw_candidates.append(runtime_dir / "graveyard.jsonl")
    raw_candidates.append(home / ".config" / "fractalpus" / "graveyard.jsonl")

    seen: set[str] = set()
    ordered: list[pathlib.Path] = []
    for candidate in raw_candidates:
        key = str(candidate.resolve())
        if key in seen:
            continue
        seen.add(key)
        ordered.append(candidate)
    return ordered


def seed_graveyard_entry(
    entry: dict[str, Any],
    path: pathlib.Path | str | None = None,
    *,
    repo_root: pathlib.Path | str = ".",
) -> bool:
    """Idempotently append a graveyard entry if its ID is not already present."""
    if not isinstance(entry, dict):
        raise ValueError("graveyard entry must be a dict")
    rec_id = _entry_id(entry)
    if rec_id == "unknown":
        raise ValueError("graveyard entry must have a non-empty id/scar_id/target_id/entry_id")

    target = pathlib.Path(path) if path is not None else pathlib.Path(repo_root) / GRAVEYARD_JSONL_RELPATH
    if target.is_file():
        existing, _ = load_graveyard_entries(target)
        if any(_entry_id(item) == rec_id for item in existing):
            return False

    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return True


def query_graveyard_recall(
    repo_root: pathlib.Path | str,
    *,
    paths: Sequence[str] = (),
    keywords: Sequence[str] = (),
    graveyard_path: pathlib.Path | str | None = None,
    ops_runtime_dir: pathlib.Path | str | None = None,
    scar_paths: Sequence[pathlib.Path | str] = (),
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run a pure read-only recall query across graveyard and Astra scar packs."""
    root = pathlib.Path(repo_root)
    now_dt = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)

    warnings: list[str] = []
    sources_checked: list[str] = []
    gy_entries: list[dict[str, Any]] = []

    if graveyard_path is not None:
        gy_path = pathlib.Path(graveyard_path)
        sources_checked.append(str(gy_path))
        gy_entries, gy_warnings = load_graveyard_entries(gy_path)
        warnings.extend(gy_warnings)
    else:
        candidates = discover_graveyard_paths(root, ops_runtime_dir=ops_runtime_dir)
        sources_checked.extend(str(p) for p in candidates)
        existing_candidates = [p for p in candidates if p.is_file()]
        if not existing_candidates:
            warnings.append(f"missing graveyard file: {root / GRAVEYARD_JSONL_RELPATH}")
        else:
            seen_ids: set[str] = set()
            for candidate in existing_candidates:
                loaded, cand_warnings = load_graveyard_entries(candidate)
                warnings.extend(cand_warnings)
                for entry in loaded:
                    rec_id = _entry_id(entry)
                    if rec_id != "unknown":
                        if rec_id in seen_ids:
                            continue
                        seen_ids.add(rec_id)
                    gy_entries.append(entry)

    verified_dead_ends: list[dict[str, Any]] = []
    stale_entries: list[dict[str, Any]] = []

    for entry in gy_entries:
        if not _matches_filters(entry, paths, keywords):
            continue
        bucket, reason = classify_graveyard_entry(entry, now_dt=now_dt)
        if bucket == "verified":
            verified_dead_ends.append(entry)
        else:
            stale_copy = dict(entry)
            stale_copy["_stale_reason"] = reason
            stale_entries.append(stale_copy)

    for sp in scar_paths:
        sources_checked.append(str(pathlib.Path(sp)))
    raw_scars, scar_warnings = load_astra_scars(scar_paths)
    warnings.extend(scar_warnings)

    astra_scars = [s for s in raw_scars if _matches_filters(s, paths, keywords)]

    return {
        "verified_dead_ends": verified_dead_ends,
        "stale_entries": stale_entries,
        "astra_scars": astra_scars,
        "warnings": warnings,
        "sources_checked": sources_checked,
    }


def _format_citation(entry: dict[str, Any]) -> str:
    src = str(entry.get("_source_path") or "unknown")
    line = entry.get("_source_line")
    idx = entry.get("_source_index")
    rec_id = _entry_id(entry)
    if isinstance(line, int):
        loc = f"{src}:{line}"
    elif isinstance(idx, int):
        loc = f"{src}[{idx}]"
    else:
        loc = src
    return f"[cite: {loc} id={rec_id}]"


def _format_item_text(entry: dict[str, Any], *, stale_reason: str | None = None) -> str:
    summary = (
        entry.get("summary")
        or entry.get("title")
        or entry.get("claim")
        or entry.get("failure_mode")
        or entry.get("reason")
        or entry.get("hypothesis")
        or ""
    )
    summary_text = " ".join(str(summary).split())
    if stale_reason:
        prefix = f"[{stale_reason}] "
    else:
        prefix = ""
    cite = _format_citation(entry)
    if summary_text:
        return f"- {prefix}{summary_text} {cite}"
    return f"- {prefix}{cite}"


def render_graveyard_recall(
    result: dict[str, Any],
    *,
    max_items: int = DEFAULT_MAX_ITEMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Render a `<graveyard_recall>` XML block with citations and explicit truncation."""
    verified: list[dict[str, Any]] = list(result.get("verified_dead_ends") or [])
    stale: list[dict[str, Any]] = list(result.get("stale_entries") or [])
    scars: list[dict[str, Any]] = list(result.get("astra_scars") or [])
    warnings: list[str] = list(result.get("warnings") or [])

    total_matched = len(verified) + len(stale) + len(scars)
    limit_items = max(0, int(max_items))
    limit_chars = max(0, int(max_chars))

    ordered_items: list[tuple[str, str]] = []
    for entry in verified:
        ordered_items.append(("verified_dead_ends", _format_item_text(entry)))
    for entry in stale:
        reason = str(entry.get("_stale_reason") or "stale")
        ordered_items.append(("stale_entries", _format_item_text(entry, stale_reason=reason)))
    for entry in scars:
        ordered_items.append(("astra_scars", _format_item_text(entry)))

    def _assemble(
        grouped: dict[str, list[str]],
        omitted_count: int,
        is_truncated: bool,
    ) -> str:
        trunc_str = "true" if is_truncated else "false"
        lines: list[str] = [
            f'<graveyard_recall total_matched="{total_matched}" omitted="{omitted_count}" truncated="{trunc_str}">'
        ]
        for section in ("verified_dead_ends", "stale_entries", "astra_scars"):
            items = grouped[section]
            lines.append(f"  <{section}>")
            for item in items:
                lines.append(f"    {xml_escape(item)}")
            lines.append(f"  </{section}>")
        if warnings:
            lines.append("  <warnings>")
            for w in warnings:
                lines.append(f"    - {xml_escape(str(w))}")
            lines.append("  </warnings>")
        lines.append("</graveyard_recall>")
        return "\n".join(lines)

    grouped: dict[str, list[str]] = {
        "verified_dead_ends": [],
        "stale_entries": [],
        "astra_scars": [],
    }
    included = 0
    for section, line_text in ordered_items:
        if included >= limit_items:
            break
        grouped[section].append(line_text)
        included += 1
        candidate = _assemble(grouped, total_matched - included, (total_matched - included) > 0)
        if limit_chars and len(candidate) > limit_chars:
            grouped[section].pop()
            included -= 1
            break

    omitted = max(0, total_matched - included)
    truncated = omitted > 0
    rendered = _assemble(grouped, omitted, truncated)
    if limit_chars and len(rendered) > limit_chars:
        # Preserve a complete, valid XML envelope with explicit truncation attributes.
        truncated = True
        rendered = _assemble(grouped, omitted, truncated)
    return rendered


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="graveyard_recall",
        description="Read-only graveyard and Astra scar recall helper.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: .)",
    )
    parser.add_argument(
        "--graveyard-path",
        default=None,
        help="Explicit path to graveyard.jsonl (overrides --repo-root/.ops/graveyard.jsonl).",
    )
    parser.add_argument(
        "--ops-runtime-dir",
        default=None,
        help="Optional runtime directory containing graveyard.jsonl or .ops/graveyard.jsonl.",
    )
    parser.add_argument(
        "--scar-pack",
        action="append",
        default=[],
        help="Optional Astra scar pack (.jsonl or .json). May be repeated.",
    )
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        help="Filter by path glob or substring. May be repeated.",
    )
    parser.add_argument(
        "--keyword",
        action="append",
        default=[],
        help="Filter by case-insensitive keyword substring. May be repeated.",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=DEFAULT_MAX_ITEMS,
        help=f"Maximum rendered items (default: {DEFAULT_MAX_ITEMS}).",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help=f"Maximum rendered characters (default: {DEFAULT_MAX_CHARS}).",
    )
    parser.add_argument(
        "--now-utc",
        default=None,
        help="ISO-8601 UTC timestamp for deterministic expiry checks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit raw JSON result instead of XML.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    result = query_graveyard_recall(
        args.repo_root,
        paths=args.path,
        keywords=args.keyword,
        graveyard_path=args.graveyard_path,
        ops_runtime_dir=args.ops_runtime_dir,
        scar_paths=args.scar_pack,
        now_utc=args.now_utc,
    )

    if args.json:
        json.dump(result, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(
            render_graveyard_recall(
                result,
                max_items=args.max_items,
                max_chars=args.max_chars,
            )
            + "\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
