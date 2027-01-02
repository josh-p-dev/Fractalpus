"""Pure-stdlib UTF-8 BOM auto-stripper, <=4KB JSONL row compactor, and SmartScript version sweeper."""
# cli-only-intentional: reason=Wired into ops_bloat_gc for on-demand and scheduled GC sweeps expiry=2027-07-01

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

UTF8_BOM = b"\xef\xbb\xbf"

CORE_ID_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "overlay_id",
        "squad_id",
        "role",
        "name",
        "schema_version",
        "status",
        "utc",
        "created_at",
        "updated_at",
    }
)

PROTECTED_SMARTSCRIPT_NAMES: frozenset[str] = frozenset(
    {
        "exec_receipts.jsonl",
        "capability_ledger.jsonl",
        "manifest.json",
        "index.json",
        "registry.json",
    }
)

_VERSION_FILE_RE = re.compile(r"^(?P<base>.+?)\.v(?P<ver>\d+)(?P<ext>\.[^.]+)?$", re.IGNORECASE)
_VERSION_DIR_RE = re.compile(r"^v(?P<ver>\d+)$", re.IGNORECASE)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_bom_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_json_payload(path: Path, text: str) -> None:
    if path.suffix.lower() == ".jsonl":
        for idx, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSONL line {idx}: {exc}") from exc
    else:
        json.loads(text)


def strip_utf8_boms(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
    include_top_level: bool = True,
) -> dict[str, Any]:
    """Scan ``.ops/**/*.json(l)`` (and optional top-level configs) and strip UTF-8 BOMs."""
    root = Path(repo_root)
    targets: list[Path] = []
    ops_dir = root / ".ops"
    if ops_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(ops_dir):
            dpath = Path(dirpath)
            for fname in filenames:
                if fname.lower().endswith((".json", ".jsonl")):
                    targets.append(dpath / fname)
    if include_top_level:
        for top_name in ("plugin.json", "fractalpus.config.json"):
            candidate = root / top_name
            if candidate.is_file():
                targets.append(candidate)

    targets.sort()
    files_scanned = 0
    bom_found = 0
    stripped = 0
    skipped = 0
    errors: list[dict[str, str]] = []
    stripped_files: list[str] = []

    for fpath in targets:
        files_scanned += 1
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            errors.append({"path": str(fpath), "error": str(exc)})
            skipped += 1
            continue
        if not raw.startswith(UTF8_BOM):
            continue
        bom_found += 1
        without_bom = raw[len(UTF8_BOM) :]
        try:
            text = without_bom.decode("utf-8")
            _validate_json_payload(fpath, text)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            skipped += 1
            errors.append({"path": str(fpath), "error": str(exc)})
            continue
        if not dry_run:
            try:
                _atomic_write_bytes(fpath, without_bom)
            except OSError as exc:
                skipped += 1
                errors.append({"path": str(fpath), "error": str(exc)})
                continue
        stripped += 1
        stripped_files.append(str(fpath))

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "files_scanned": files_scanned,
        "bom_found": bom_found,
        "stripped": stripped,
        "skipped": skipped,
        "errors": errors,
        "stripped_files": stripped_files,
    }


def _serialized_len(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _truncate_str_to_bytes(value: str, target_len: int) -> str:
    if target_len <= 3:
        return value[: max(0, target_len)]
    encoded = value.encode("utf-8")
    if len(encoded) <= target_len:
        return value
    cut = encoded[: target_len - 3].decode("utf-8", errors="ignore")
    return f"{cut}..."


def _truncate_str_to_serialized_bytes(value: str, max_bytes: int) -> str:
    """Truncate ``value`` so its JSON-serialized UTF-8 representation fits in ``max_bytes``."""
    if max_bytes <= 2:
        return ""
    if _serialized_len(value) <= max_bytes:
        return value
    suffix = "..."
    lo, hi = 0, len(value)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = f"{value[:mid]}{suffix}" if max_bytes >= 5 else value[:mid]
        if _serialized_len(candidate) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _compact_json_object(obj: dict[str, Any], max_row_bytes: int) -> dict[str, Any]:
    if _serialized_len(obj) <= max_row_bytes:
        return obj

    work = json.loads(json.dumps(obj, ensure_ascii=False))
    work["_compacted"] = True

    def _shrink_values(node: Any, str_cap: int, list_cap: int) -> Any:
        if isinstance(node, str):
            return _truncate_str_to_serialized_bytes(node, str_cap)
        if isinstance(node, list):
            return [_shrink_values(item, str_cap, list_cap) for item in node[:list_cap]]
        if isinstance(node, dict):
            return {k: _shrink_values(v, str_cap, list_cap) for k, v in node.items()}
        return node

    # Pass 1: iteratively trim longest non-core string fields by serialized byte length.
    for _ in range(32):
        total_len = _serialized_len(work)
        if total_len <= max_row_bytes:
            return work
        longest_key: str | None = None
        longest_len = 0
        for k, v in work.items():
            if k in CORE_ID_KEYS or k == "_compacted":
                continue
            if isinstance(v, str):
                vlen = _serialized_len(v)
                if vlen > longest_len and vlen > 18:
                    longest_key = k
                    longest_len = vlen
        if longest_key is None:
            break
        cur_excess = total_len - max_row_bytes
        new_cap = max(18, longest_len - max(cur_excess, longest_len // 2))
        work[longest_key] = _truncate_str_to_serialized_bytes(work[longest_key], new_cap)

    # Pass 2: recursively shrink non-core lists/dicts/strings.
    for str_cap, list_cap in ((256, 16), (128, 8), (64, 4), (32, 2), (16, 1)):
        if _serialized_len(work) <= max_row_bytes:
            return work
        for k in list(work.keys()):
            if k in CORE_ID_KEYS or k == "_compacted":
                continue
            work[k] = _shrink_values(work[k], str_cap, list_cap)

    # Pass 3: drop largest non-core keys until row fits.
    while _serialized_len(work) > max_row_bytes:
        removable = [k for k in work if k not in CORE_ID_KEYS and k != "_compacted"]
        if not removable:
            break
        victim = max(removable, key=lambda k: _serialized_len(work[k]))
        del work[victim]

    # Pass 4: if core keys alone still exceed budget, trim longest core string.
    while _serialized_len(work) > max_row_bytes:
        str_keys = [k for k, v in work.items() if isinstance(v, str) and _serialized_len(v) > 6]
        if not str_keys:
            break
        victim = max(str_keys, key=lambda k: _serialized_len(work[k]))
        cur_len = _serialized_len(work[victim])
        work[victim] = _truncate_str_to_serialized_bytes(work[victim], max(6, cur_len // 2))

    return work


def compact_jsonl_rows(
    path: str | Path,
    *,
    max_row_bytes: int = 4096,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compact any JSONL object rows exceeding ``max_row_bytes`` while preserving core IDs."""
    target = Path(path)
    if not target.is_file():
        return {
            "ok": True,
            "path": str(target),
            "dry_run": bool(dry_run),
            "rows_total": 0,
            "rows_compacted": 0,
            "max_row_bytes_before": 0,
            "max_row_bytes_after": 0,
            "invalid_lines": 0,
        }

    raw = target.read_bytes()
    has_bom = raw.startswith(UTF8_BOM)
    text = (raw[len(UTF8_BOM) :] if has_bom else raw).decode("utf-8", errors="replace")

    out_lines: list[str] = []
    rows_total = 0
    rows_compacted = 0
    invalid_lines = 0
    max_before = 0
    max_after = 0
    changed = has_bom

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        rows_total += 1
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            invalid_lines += 1
            b_len = len(stripped.encode("utf-8"))
            max_before = max(max_before, b_len)
            max_after = max(max_after, b_len)
            out_lines.append(stripped)
            continue

        compact_line = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
        raw_bytes = len(stripped.encode("utf-8"))
        b_compact = len(compact_line.encode("utf-8"))
        max_before = max(max_before, raw_bytes)

        if isinstance(parsed, dict) and b_compact > max_row_bytes:
            compacted = _compact_json_object(parsed, max_row_bytes)
            new_line = json.dumps(compacted, separators=(",", ":"), ensure_ascii=False)
            b_after = len(new_line.encode("utf-8"))
            out_lines.append(new_line)
            max_after = max(max_after, b_after)
            rows_compacted += 1
            changed = True
        elif raw_bytes > max_row_bytes:
            out_lines.append(compact_line)
            max_after = max(max_after, b_compact)
            rows_compacted += 1
            changed = True
        else:
            out_lines.append(stripped)
            max_after = max(max_after, raw_bytes)

    if changed and not dry_run:
        payload = ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
        _atomic_write_bytes(target, payload)

    return {
        "ok": True,
        "path": str(target),
        "dry_run": bool(dry_run),
        "rows_total": rows_total,
        "rows_compacted": rows_compacted,
        "max_row_bytes_before": max_before,
        "max_row_bytes_after": max_after,
        "invalid_lines": invalid_lines,
    }


def _collect_active_refs(smartscripts_dir: Path) -> set[str]:
    refs: set[str] = set()
    for name in ("manifest.json", "index.json", "registry.json"):
        idx = smartscripts_dir / name
        if not idx.is_file():
            continue
        try:
            raw = idx.read_bytes()
            text = raw.removeprefix(UTF8_BOM).decode("utf-8")
            for token in re.findall(r"[\w./\\-]+\.(?:json|jsonl|yaml|yml|py|blood|md)", text):
                refs.add(Path(token).name)
        except (OSError, UnicodeDecodeError):
            continue
    return refs


def _parse_versioned_entry(fpath: Path, smartscripts_dir: Path) -> tuple[str, int] | None:
    rel = fpath.relative_to(smartscripts_dir)
    if len(rel.parts) >= 2:
        for i, part in enumerate(rel.parts[:-1]):
            dm = _VERSION_DIR_RE.match(part)
            if dm:
                workflow = "/".join(rel.parts[:i]) or "root"
                return workflow, int(dm.group("ver"))
    fm = _VERSION_FILE_RE.match(fpath.name)
    if fm:
        parent = rel.parent.as_posix()
        base = fm.group("base")
        workflow = f"{parent}/{base}" if parent != "." else base
        return workflow, int(fm.group("ver"))
    return None


def sweep_smartscript_versions(
    smartscripts_dir: str | Path,
    *,
    max_files: int = 199,
    keep_versions: int = 2,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune stale versioned SmartScript files keeping the newest ``keep_versions`` per workflow."""
    root = Path(smartscripts_dir)
    if not root.is_dir():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "files_before": 0,
            "files_after": 0,
            "pruned_count": 0,
            "pruned_paths": [],
            "kept_versions": max(1, int(keep_versions)),
        }

    all_files = sorted(p for p in root.rglob("*") if p.is_file())
    files_before = len(all_files)
    active_refs = _collect_active_refs(root)
    keep_n = max(1, int(keep_versions))

    groups: dict[str, list[tuple[int, Path]]] = {}
    for fpath in all_files:
        if fpath.name in PROTECTED_SMARTSCRIPT_NAMES or fpath.name in active_refs:
            continue
        parsed = _parse_versioned_entry(fpath, root)
        if parsed is None:
            continue
        workflow, ver = parsed
        groups.setdefault(workflow, []).append((ver, fpath))

    to_prune: list[Path] = []
    surviving_versioned: list[tuple[int, Path]] = []
    for _wf, entries in sorted(groups.items()):
        entries.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        for idx, (ver, fpath) in enumerate(entries):
            if idx >= keep_n:
                to_prune.append(fpath)
            else:
                surviving_versioned.append((ver, fpath))

    # If still >= max_files, prune oldest surviving non-active versioned artifacts.
    remaining_count = files_before - len(to_prune)
    if remaining_count >= max_files and surviving_versioned:
        surviving_versioned.sort(key=lambda item: (item[0], item[1].as_posix()))
        for _ver, fpath in surviving_versioned:
            if remaining_count < max_files:
                break
            to_prune.append(fpath)
            remaining_count -= 1

    pruned_paths: list[str] = []
    for fpath in to_prune:
        pruned_paths.append(str(fpath))
        if not dry_run:
            try:
                fpath.unlink()
            except OSError:
                pass

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "files_before": files_before,
        "files_after": files_before - len(pruned_paths),
        "pruned_count": len(pruned_paths),
        "pruned_paths": pruned_paths,
        "kept_versions": keep_n,
    }


def run_bom_and_jsonl_compaction(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
    max_row_bytes: int = 4096,
    max_smartscript_files: int = 199,
    keep_versions: int = 2,
) -> dict[str, Any]:
    """Orchestrate BOM stripping, specialization JSONL compaction, and SmartScript version sweep."""
    root = Path(repo_root)
    bom_result = strip_utf8_boms(root, dry_run=dry_run)
    compaction_results: dict[str, dict[str, Any]] = {}
    for rel in (
        ".ops/specialization/overlays.jsonl",
        ".ops/specialization/squads.jsonl",
        ".ops/squads.jsonl",
    ):
        target = root / rel
        if target.is_file():
            compaction_results[rel] = compact_jsonl_rows(
                target,
                max_row_bytes=max_row_bytes,
                dry_run=dry_run,
            )
    smartscripts_dir = root / ".ops" / "smartscripts"
    sweep_result = sweep_smartscript_versions(
        smartscripts_dir,
        max_files=max_smartscript_files,
        keep_versions=keep_versions,
        dry_run=dry_run,
    )
    reconcile_result: dict[str, Any]
    try:
        from fractalpus.specialization.hygiene_reconciler import (
            reconcile_specialization_dir,
        )

        reconcile_result = reconcile_specialization_dir(root, dry_run=dry_run)
    except (OSError, ValueError, ImportError) as exc:  # pragma: no cover - fail-open hygiene sweep
        reconcile_result = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "bom_strip": bom_result,
        "jsonl_compaction": compaction_results,
        "smartscript_sweep": sweep_result,
        "specialization_reconcile": reconcile_result,
    }
