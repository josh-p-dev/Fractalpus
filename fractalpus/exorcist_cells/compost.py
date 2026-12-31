"""Lossless archival and distillation of confirmed Bucket B rules."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .harvester_docs import (
    _is_compostable_rule_doc,
    _prune_empty_markdown_headings,
)
from .models import (
    _MARKDOWN_HEADING_RE,
    DEFAULT_ARCHIVE_REL_DIR,
    EVALUATION_MODE_HARVEST_ONLY,
    SCHEMA_VERSION,
    CompostResult,
    ExorcismAssessment,
    _sha256_bytes,
    _utc_timestamp_slug,
    emit_exorcist_decision_effect,
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _normalize_safe_rel_path(raw_path: Any) -> str:
    """Validate and normalize a repository-relative POSIX path."""
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError(f"Expected non-empty relative path string, got {raw_path!r}")
    if "\x00" in raw_path:
        raise ValueError(f"Path contains null byte: {raw_path!r}")
    if raw_path.startswith(("/", "\\")):
        raise ValueError(f"Absolute path not allowed: {raw_path!r}")
    if _WINDOWS_DRIVE_RE.match(raw_path):
        raise ValueError(f"Windows drive path not allowed: {raw_path!r}")
    parts = [part for part in re.split(r"[/\\]+", raw_path) if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Invalid or escaping relative path: {raw_path!r}")
    return "/".join(parts)


def _parse_line_range(item: Mapping[str, Any]) -> tuple[int, int]:
    """Validate and return an inclusive 1-based (start_line, end_line) range."""
    start_raw = item.get("start_line", 1)
    if not isinstance(start_raw, int) or isinstance(start_raw, bool) or start_raw < 1:
        raise ValueError(f"Invalid start_line: {start_raw!r}")
    end_raw = item.get("end_line", start_raw)
    if not isinstance(end_raw, int) or isinstance(end_raw, bool) or end_raw < start_raw:
        raise ValueError(f"Invalid end_line: {end_raw!r} for start_line={start_raw!r}")
    return start_raw, end_raw


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def apply_lossless_compost(
    repo_root: str | Path,
    assessment: ExorcismAssessment,
    *,
    dry_run: bool = True,
    archive_root: str | Path | None = None,
    confirmed_judgment_ids: Sequence[str] | None = None,
    timestamp: str | None = None,
    include_non_rule_docs: bool = False,
) -> CompostResult:
    """Losslessly archive and distill confirmed Bucket B lines while protecting Bucket A."""
    repo_label = Path(repo_root).name

    def _emit_compost(
        *,
        after: str,
        receipt_id: str,
        effective: bool,
        detail: dict[str, Any] | None = None,
    ) -> None:
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.compost",
            action="apply_lossless_compost",
            consumer_id="exorcist.lossless_compost_consumer",
            activation_mechanism="fractalpus.exorcist_cells.compost:apply_lossless_compost",
            before=(
                f"repo={repo_label},mode={assessment.evaluation_mode},"
                f"dry_run={bool(dry_run)}"
            ),
            after=after,
            receipt_id=receipt_id,
            effective=effective,
            ops_dir=None,
            detail=detail,
        )

    if assessment.evaluation_mode == EVALUATION_MODE_HARVEST_ONLY:
        _emit_compost(
            after="refused:harvest_only_awaiting_intelligence",
            receipt_id=f"{repo_label}:compost:refused",
            effective=False,
            detail={
                "repo_name": repo_label,
                "evaluation_mode": assessment.evaluation_mode,
                "dry_run": bool(dry_run),
                "reason": "harvest_only_awaiting_intelligence",
            },
        )
        raise ValueError(
            "Refusing to apply compost in harvest_only_awaiting_intelligence mode. "
            "Run Intelligence evaluation (--live-jev or --council-verdicts) first."
        )

    root = Path(repo_root).resolve()
    arch_base = (
        Path(archive_root).resolve()
        if archive_root is not None
        else (root / DEFAULT_ARCHIVE_REL_DIR)
    )
    ts = timestamp or _utc_timestamp_slug()
    run_archive_dir = arch_base / ts
    manifest_file = run_archive_dir / "archive_manifest.json"

    confirmed_set = (
        set(confirmed_judgment_ids) if confirmed_judgment_ids is not None else None
    )

    protected_by_file: dict[str, list[dict[str, Any]]] = {}
    protected_lines_by_file: dict[str, set[int]] = {}
    for item in assessment.bucket_a_protected_invariants:
        if not isinstance(item, Mapping):
            raise TypeError(
                f"Malformed Bucket A protected invariant entry: expected mapping, got {type(item).__name__}"
            )
        rel = _normalize_safe_rel_path(item.get("path"))
        start_ln, end_ln = _parse_line_range(item)
        protected_by_file.setdefault(rel, []).append(dict(item))
        line_set = protected_lines_by_file.setdefault(rel, set())
        for ln in range(start_ln, end_ln + 1):
            line_set.add(ln)

    targets_by_file: dict[str, list[tuple[dict[str, Any], int, int]]] = {}
    for item in assessment.bucket_b_challenge_questions:
        if not isinstance(item, Mapping) or not item.get("compost_candidate"):
            continue
        jid = str(item.get("judgment_id", ""))
        if confirmed_set is not None and jid not in confirmed_set:
            continue
        rel = _normalize_safe_rel_path(item.get("path"))
        start_ln, end_ln = _parse_line_range(item)
        if not include_non_rule_docs and not _is_compostable_rule_doc(rel):
            continue
        targets_by_file.setdefault(rel, []).append((dict(item), start_ln, end_ln))

    if not targets_by_file:
        result = CompostResult(
            applied=not dry_run,
            dry_run=dry_run,
            archive_dir=None,
            manifest_path=None,
            archived_files=(),
            distilled_files=(),
            protected_invariants_verified=True,
        )
        _emit_compost(
            after=f"applied={result.applied},dry_run={result.dry_run},distilled=0,archived=0",
            receipt_id=f"{root.name}:compost:{ts}:no_targets",
            effective=False,
            detail={
                "repo_name": root.name,
                "applied": result.applied,
                "dry_run": result.dry_run,
                "archived_count": 0,
                "distilled_count": 0,
                "reason": "no_targets",
            },
        )
        return result

    # Pre-compute planned backups and distilled outputs before touching disk.
    originals: dict[str, bytes] = {}
    planned_new_bytes: dict[str, bytes] = {}
    archived_records: list[dict[str, Any]] = []
    distilled_records: list[dict[str, Any]] = []

    for rel in sorted(targets_by_file.keys()):
        target_path = (root / rel).resolve()
        try:
            target_path.relative_to(root)
        except ValueError as exc:
            _emit_compost(
                after=f"rejected:target_escapes_repo_root:{rel}",
                receipt_id=f"{root.name}:compost:{ts}:path_escape",
                effective=False,
                detail={
                    "repo_name": root.name,
                    "dry_run": bool(dry_run),
                    "reason": "target_escapes_repo_root",
                    "target_rel": rel,
                },
            )
            raise ValueError(f"Compost target escapes repo root: {rel}") from exc
        if not target_path.is_file():
            continue

        raw_bytes = target_path.read_bytes()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        orig_lines = raw_text.splitlines(keepends=True)

        prot_lines = set(protected_lines_by_file.get(rel, set()))
        if rel.lower().endswith((".md", ".mdc")):
            # Preserve the document's top-level H1 heading (# ...) during distillation.
            for line_no, ln in enumerate(orig_lines, start=1):
                stripped = ln.strip()
                if not stripped:
                    continue
                m = _MARKDOWN_HEADING_RE.match(stripped)
                if m and len(m.group(1)) == 1:
                    prot_lines.add(line_no)
                break
        remove_lines: set[int] = set()
        composted_units = 0
        for _item, start_ln, end_ln in targets_by_file[rel]:
            candidate_range = set(range(start_ln, end_ln + 1)) - prot_lines
            if candidate_range:
                remove_lines.update(candidate_range)
                composted_units += 1

        if not remove_lines:
            continue

        originals[rel] = raw_bytes
        new_lines = [
            ln
            for idx, ln in enumerate(orig_lines, start=1)
            if idx not in remove_lines
        ]
        if rel.lower().endswith((".md", ".mdc")):
            new_lines = _prune_empty_markdown_headings(new_lines)
        new_bytes = "".join(new_lines).encode("utf-8")
        planned_new_bytes[rel] = new_bytes

        archived_records.append(
            {
                "original_path": rel,
                "archive_path": f"{ts}/{rel}",
                "sha256": _sha256_bytes(raw_bytes),
                "byte_size": len(raw_bytes),
            }
        )
        distilled_records.append(
            {
                "path": rel,
                "preserved_invariants_count": len(protected_by_file.get(rel, ())),
                "composted_units_count": composted_units,
                "sha256": _sha256_bytes(new_bytes),
            }
        )

    if dry_run:
        result = CompostResult(
            applied=False,
            dry_run=True,
            archive_dir=str(run_archive_dir) if archived_records else None,
            manifest_path=str(manifest_file) if archived_records else None,
            archived_files=tuple(archived_records),
            distilled_files=tuple(distilled_records),
            protected_invariants_verified=True,
        )
        _emit_compost(
            after=(
                f"applied=False,dry_run=True,"
                f"distilled={len(result.distilled_files)},"
                f"archived={len(result.archived_files)}"
            ),
            receipt_id=f"{root.name}:compost:{ts}:dry_run",
            effective=False,
            detail={
                "repo_name": root.name,
                "applied": False,
                "dry_run": True,
                "archived_count": len(result.archived_files),
                "distilled_count": len(result.distilled_files),
            },
        )
        return result

    if not originals:
        result = CompostResult(
            applied=True,
            dry_run=False,
            archive_dir=None,
            manifest_path=None,
            archived_files=(),
            distilled_files=(),
            protected_invariants_verified=True,
        )
        _emit_compost(
            after="applied=True,dry_run=False,distilled=0,archived=0",
            receipt_id=f"{root.name}:compost:{ts}:no_originals",
            effective=False,
            detail={
                "repo_name": root.name,
                "applied": True,
                "dry_run": False,
                "archived_count": 0,
                "distilled_count": 0,
                "reason": "no_applicable_lines",
            },
        )
        return result

    # Step 1: Write byte-for-byte backups and SHA-256 manifest BEFORE any edits.
    run_archive_dir.mkdir(parents=True, exist_ok=True)
    for rel, raw_bytes in originals.items():
        arch_dest = run_archive_dir / rel
        arch_dest.parent.mkdir(parents=True, exist_ok=True)
        arch_dest.write_bytes(raw_bytes)

    manifest_payload = {
        "schema_version": SCHEMA_VERSION,
        "repo_label": root.name,
        "timestamp": ts,
        "evaluation_mode": assessment.evaluation_mode,
        "archived_files": archived_records,
    }
    manifest_file.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    # Step 2: Apply distillations and verify EVERY Bucket A excerpt remains intact.
    modified_rels: list[str] = []
    try:
        for rel, new_bytes in planned_new_bytes.items():
            target_path = (root / rel).resolve()
            _atomic_write_bytes(target_path, new_bytes)
            modified_rels.append(rel)

            written_text = target_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            for inv in protected_by_file.get(rel, ()):
                excerpt = str(inv.get("excerpt", "")).replace("\r\n", "\n").strip()
                if excerpt and excerpt not in written_text:
                    raise RuntimeError(
                        f"Protected Bucket A invariant {inv.get('judgment_id')} "
                        f"missing from {rel} after distillation; rolling back."
                    )
    except Exception as exc:
        for mrel in modified_rels:
            restore_path = (root / mrel).resolve()
            _atomic_write_bytes(restore_path, originals[mrel])
        try:
            manifest_payload["rolled_back"] = True
            manifest_payload["rollback_reason"] = f"{type(exc).__name__}: {exc}"
            manifest_payload["rolled_back_files"] = list(modified_rels)
            manifest_file.write_text(
                json.dumps(manifest_payload, indent=2, sort_keys=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        _emit_compost(
            after=f"rolled_back:{type(exc).__name__}",
            receipt_id=f"{root.name}:compost:{ts}:rollback",
            effective=False,
            detail={
                "repo_name": root.name,
                "applied": False,
                "dry_run": False,
                "rolled_back": True,
                "rolled_back_files": list(modified_rels),
                "error_type": type(exc).__name__,
            },
        )
        raise

    result = CompostResult(
        applied=True,
        dry_run=False,
        archive_dir=str(run_archive_dir),
        manifest_path=str(manifest_file),
        archived_files=tuple(archived_records),
        distilled_files=tuple(distilled_records),
        protected_invariants_verified=True,
    )
    _emit_compost(
        after=(
            f"applied={result.applied},dry_run={result.dry_run},"
            f"distilled={len(result.distilled_files)},"
            f"archived={len(result.archived_files)}"
        ),
        receipt_id=f"{root.name}:compost:{ts}",
        effective=bool(result.applied and not result.dry_run and result.distilled_files),
        detail={
            "repo_name": root.name,
            "applied": result.applied,
            "dry_run": result.dry_run,
            "archive_dir": result.archive_dir,
            "manifest_path": result.manifest_path,
            "archived_count": len(result.archived_files),
            "distilled_count": len(result.distilled_files),
        },
    )
    return result
