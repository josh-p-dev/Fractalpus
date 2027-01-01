"""Core dataclasses, repository scanner, and integration leverage backlog builder."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any

from .graph import (
    CLI_WRAPPER_ONLY,
    LIFECYCLE_CALLER_PREFIXES,
    TRUE_LIFECYCLE_CONSUMED,
    UNREALIZED_POTENTIAL,
    _ParsedModule,
    _compute_transitive_lifecycle_callers,
    _extract_edges,
    _is_cli_wrapper,
    _is_lifecycle_caller,
    _is_target_organ,
    _module_identity,
    _organ_id_from_rel,
    _subpackage_from_rel,
)
from .receipts import (
    _compute_graph_digest,
    _count_loc,
    _count_stmts,
    _detect_decision_instrumentation,
    _extract_public_symbols,
    _infer_target_surface,
    _utc_now_iso,
)

_SCHEMA_VERSION = "1.0"
_CACHE_SCHEMA_VERSION = "2.0"
_SCAN_ROOTS: tuple[str, ...] = ("fractalpus", "hooks", "scripts", "tests")
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".worktrees",
        "worktrees",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
    }
)


@dataclass(frozen=True)
class OrganConsumptionRecord:
    organ_id: str
    rel_path: str
    subpackage: str
    classification: str
    imported_by: tuple[str, ...]
    invoked_by: tuple[str, ...]
    lifecycle_callers: tuple[str, ...]
    transitive_lifecycle_callers: tuple[str, ...]
    cli_wrapper_callers: tuple[str, ...]
    test_callers: tuple[str, ...]
    other_callers: tuple[str, ...]
    is_direct_lifecycle: bool
    is_transitive_lifecycle: bool
    public_symbols: tuple[str, ...]
    has_decision_instrumentation: bool
    loc: int
    stmt_count: int
    compost_eligible: bool
    recommended_action: str
    suggested_target_surface: str
    import_only_callers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "rel_path": self.rel_path,
            "subpackage": self.subpackage,
            "classification": self.classification,
            "imported_by": list(self.imported_by),
            "invoked_by": list(self.invoked_by),
            "import_only_callers": list(self.import_only_callers),
            "lifecycle_callers": list(self.lifecycle_callers),
            "transitive_lifecycle_callers": list(self.transitive_lifecycle_callers),
            "cli_wrapper_callers": list(self.cli_wrapper_callers),
            "test_callers": list(self.test_callers),
            "other_callers": list(self.other_callers),
            "is_direct_lifecycle": self.is_direct_lifecycle,
            "is_transitive_lifecycle": self.is_transitive_lifecycle,
            "public_symbols": list(self.public_symbols),
            "has_decision_instrumentation": self.has_decision_instrumentation,
            "loc": self.loc,
            "stmt_count": self.stmt_count,
            "compost_eligible": self.compost_eligible,
            "recommended_action": self.recommended_action,
            "suggested_target_surface": self.suggested_target_surface,
        }


@dataclass(frozen=True)
class IntegrationBacklogEntry:
    organ_id: str
    rel_path: str
    classification: str
    leverage_score: float
    score_breakdown: dict[str, float]
    suggested_target_surface: str
    cli_wrapper_callers: tuple[str, ...]
    test_caller_count: int
    public_symbol_count: int
    has_decision_instrumentation: bool
    loc: int
    stmt_count: int
    compost_eligible: bool
    recommended_action: str
    rank: int
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "rel_path": self.rel_path,
            "classification": self.classification,
            "leverage_score": self.leverage_score,
            "score_breakdown": dict(self.score_breakdown),
            "suggested_target_surface": self.suggested_target_surface,
            "cli_wrapper_callers": list(self.cli_wrapper_callers),
            "test_caller_count": self.test_caller_count,
            "public_symbol_count": self.public_symbol_count,
            "has_decision_instrumentation": self.has_decision_instrumentation,
            "loc": self.loc,
            "stmt_count": self.stmt_count,
            "compost_eligible": self.compost_eligible,
            "recommended_action": self.recommended_action,
            "rank": self.rank,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class LifecycleConsumptionReport:
    schema_version: str
    repo_root: str
    generated_at_utc: str
    include_transitive: bool
    lifecycle_caller_prefixes: tuple[str, ...]
    total_organs: int
    counts: dict[str, int]
    records: tuple[OrganConsumptionRecord, ...]
    command_wrappers: tuple[str, ...]
    highest_leverage_unconsumed: tuple[IntegrationBacklogEntry, ...]
    parse_errors: tuple[dict[str, str], ...]
    graph_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "generated_at_utc": self.generated_at_utc,
            "include_transitive": self.include_transitive,
            "lifecycle_caller_prefixes": list(self.lifecycle_caller_prefixes),
            "total_organs": self.total_organs,
            "counts": dict(self.counts),
            "records": [record.to_dict() for record in self.records],
            "command_wrappers": list(self.command_wrappers),
            "highest_leverage_unconsumed": [
                entry.to_dict() for entry in self.highest_leverage_unconsumed
            ],
            "parse_errors": [dict(err) for err in self.parse_errors],
            "graph_digest": self.graph_digest,
        }


def build_highest_leverage_backlog(
    records: Sequence[OrganConsumptionRecord],
    *,
    limit: int | None = None,
) -> list[IntegrationBacklogEntry]:
    """Rank all unconsumed organs by deterministic integration leverage.

    Follows Rev 62 Pillar-4: every entry has ``compost_eligible=False`` and
    prescribes wiring into an active lifecycle surface.
    """
    candidates = [
        rec
        for rec in records
        if rec.classification in (CLI_WRAPPER_ONLY, UNREALIZED_POTENTIAL)
    ]
    scored: list[tuple[float, OrganConsumptionRecord, dict[str, float]]] = []
    for rec in candidates:
        breakdown: dict[str, float] = {
            "cli_wrapper_readiness": 30.0 if rec.cli_wrapper_callers else 0.0,
            "public_api_richness": round(6.0 * math.log1p(len(rec.public_symbols)), 4),
            "decision_instrumentation": 15.0
            if rec.has_decision_instrumentation
            else 0.0,
            "test_coverage": round(8.0 * math.log1p(len(rec.test_callers)), 4),
            "substantive_size": round(4.0 * math.log1p(rec.loc), 4),
            "target_surface_clarity": 5.0 if rec.suggested_target_surface else 0.0,
        }
        total = round(sum(breakdown.values()), 4)
        scored.append((total, rec, breakdown))

    scored.sort(key=lambda item: (-item[0], item[1].organ_id))
    if limit is not None:
        if limit <= 0:
            return []
        scored = scored[:limit]

    entries: list[IntegrationBacklogEntry] = []
    for rank, (score, rec, breakdown) in enumerate(scored, start=1):
        action = (
            "wire_cli_into_lifecycle"
            if rec.classification == CLI_WRAPPER_ONLY
            else "wire_into_lifecycle"
        )
        parts: list[str] = []
        if rec.cli_wrapper_callers:
            parts.append(
                f"already wrapped by {len(rec.cli_wrapper_callers)} CLI command(s)"
            )
        else:
            parts.append("unrealized integration potential")
        parts.append(f"{len(rec.public_symbols)} public symbol(s)")
        parts.append(f"{len(rec.test_callers)} test caller(s)")
        if rec.has_decision_instrumentation:
            parts.append("decision-instrumented")
        parts.append(f"target surface {rec.suggested_target_surface}")
        rationale = f"Candidate for lifecycle integration ({'; '.join(parts)})."
        entries.append(
            IntegrationBacklogEntry(
                organ_id=rec.organ_id,
                rel_path=rec.rel_path,
                classification=rec.classification,
                leverage_score=score,
                score_breakdown=breakdown,
                suggested_target_surface=rec.suggested_target_surface,
                cli_wrapper_callers=rec.cli_wrapper_callers,
                test_caller_count=len(rec.test_callers),
                public_symbol_count=len(rec.public_symbols),
                has_decision_instrumentation=rec.has_decision_instrumentation,
                loc=rec.loc,
                stmt_count=rec.stmt_count,
                compost_eligible=False,
                recommended_action=action,
                rank=rank,
                rationale=rationale,
            )
        )
    return entries


def _cache_file_path(root: Path) -> Path:
    return root / ".ops" / "cache" / "lifecycle_ast_cache.json"


def _compute_module_set_digest(module_to_path: dict[str, str]) -> str:
    raw = json.dumps(
        sorted(module_to_path.items()),
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _load_ast_cache(cache_path: Path) -> dict[str, Any]:
    try:
        if not cache_path.is_file():
            return {}
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("schema_version") != _CACHE_SCHEMA_VERSION:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return data


def _save_ast_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    tmp_path: str | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=cache_path.parent,
            mode="w",
            encoding="utf-8",
            newline="\n",
            delete=False,
        ) as tmp:
            json.dump(payload, tmp, separators=(",", ":"), sort_keys=True)
            tmp_path = tmp.name
        os.replace(tmp_path, cache_path)
    except (OSError, TypeError, ValueError):
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _parse_single_module(
    py_path: Path,
    rel_path: str,
    mtime_ns: int,
    size: int,
) -> tuple[str, int, int, _ParsedModule | None, dict[str, str] | None]:
    try:
        raw_bytes = py_path.read_bytes()
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
        return (
            rel_path,
            mtime_ns,
            size,
            None,
            {
                "path": rel_path,
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
    mod_name, enclosing_pkg = _module_identity(rel_path)
    parsed = _ParsedModule(
        rel_path=rel_path,
        module_name=mod_name,
        enclosing_package=enclosing_pkg,
        tree=tree,
        loc=_count_loc(source),
        stmt_count=_count_stmts(tree),
        public_symbols=_extract_public_symbols(tree),
        has_decision_instrumentation=_detect_decision_instrumentation(tree),
    )
    return rel_path, mtime_ns, size, parsed, None


def scan_lifecycle_consumption(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> LifecycleConsumptionReport:
    """Scan ``repo_root`` and classify lifecycle consumption of every Fractalpus organ."""
    root = Path(repo_root).resolve()
    parse_errors: list[dict[str, str]] = []
    parsed_modules: dict[str, _ParsedModule] = {}
    file_meta: dict[str, dict[str, Any]] = {}
    module_to_path: dict[str, str] = {}
    command_wrappers: list[str] = []
    target_organs: list[str] = []

    cache_path = _cache_file_path(root)
    cache_data = _load_ast_cache(cache_path)
    cached_entries: dict[str, Any] = cache_data.get("entries", {})
    cached_module_digest = str(cache_data.get("module_set_digest") or "")

    file_records: list[tuple[Path, str, int, int]] = []
    for scan_dir_name in _SCAN_ROOTS:
        scan_dir = root / scan_dir_name
        if not scan_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(scan_dir, topdown=True):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                py_path = Path(dirpath) / fname
                try:
                    rel_path = py_path.relative_to(root).as_posix()
                    st = py_path.stat()
                except (OSError, ValueError):
                    continue
                if _is_cli_wrapper(rel_path):
                    command_wrappers.append(rel_path)
                if _is_target_organ(rel_path):
                    target_organs.append(rel_path)
                file_records.append((py_path, rel_path, st.st_mtime_ns, st.st_size))

    to_parse: list[tuple[Path, str, int, int]] = []
    reusable_edges: dict[str, tuple[set[str], set[str]]] = {}
    for py_path, rel_path, mtime_ns, size in file_records:
        entry = cached_entries.get(rel_path)
        if (
            isinstance(entry, dict)
            and entry.get("schema_version") == _CACHE_SCHEMA_VERSION
            and entry.get("mtime_ns") == mtime_ns
            and entry.get("size") == size
        ):
            mod_name = str(entry.get("module_name") or "")
            if mod_name:
                module_to_path[mod_name] = rel_path
            file_meta[rel_path] = dict(entry)
            imp_list = entry.get("imported_paths")
            inv_list = entry.get("invoked_paths")
            if isinstance(imp_list, list) and isinstance(inv_list, list):
                reusable_edges[rel_path] = (set(imp_list), set(inv_list))
        else:
            to_parse.append((py_path, rel_path, mtime_ns, size))

    worker_count = os.cpu_count() or 1
    if to_parse:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            results = list(
                pool.map(
                    lambda item: _parse_single_module(*item),
                    to_parse,
                )
            )
        for rel_path, mtime_ns, size, parsed, err in results:
            if err is not None:
                parse_errors.append(err)
                continue
            if parsed is None:
                continue
            if parsed.module_name:
                module_to_path[parsed.module_name] = rel_path
            parsed_modules[rel_path] = parsed
            file_meta[rel_path] = {
                "schema_version": _CACHE_SCHEMA_VERSION,
                "mtime_ns": mtime_ns,
                "size": size,
                "module_name": parsed.module_name,
                "enclosing_package": parsed.enclosing_package,
                "loc": parsed.loc,
                "stmt_count": parsed.stmt_count,
                "public_symbols": list(parsed.public_symbols),
                "has_decision_instrumentation": parsed.has_decision_instrumentation,
            }

    module_set_digest = _compute_module_set_digest(module_to_path)
    cache_module_match = bool(cached_module_digest and cached_module_digest == module_set_digest)

    # If the module set changed, any cached file without a parsed tree needs re-parsing for edges.
    if not cache_module_match:
        need_reparse = [
            (py_path, rel_path, mtime_ns, size)
            for py_path, rel_path, mtime_ns, size in file_records
            if rel_path in file_meta and rel_path not in parsed_modules
        ]
        if need_reparse:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                reparsed = list(
                    pool.map(
                        lambda item: _parse_single_module(*item),
                        need_reparse,
                    )
                )
            for rel_path, mtime_ns, size, parsed, err in reparsed:
                if err is not None:
                    parse_errors.append(err)
                    file_meta.pop(rel_path, None)
                    continue
                if parsed is not None:
                    parsed_modules[rel_path] = parsed

    all_paths = sorted(file_meta)
    imported_by: dict[str, set[str]] = {p: set() for p in all_paths}
    invoked_by: dict[str, set[str]] = {p: set() for p in all_paths}
    non_test_invocations: dict[str, set[str]] = {}
    new_cache_entries: dict[str, dict[str, Any]] = {}

    for rel_path in all_paths:
        meta = file_meta[rel_path]
        if (
            cache_module_match
            and rel_path not in parsed_modules
            and rel_path in reusable_edges
        ):
            imp_targets, inv_targets = reusable_edges[rel_path]
        else:
            parsed = parsed_modules.get(rel_path)
            if parsed is None:
                continue
            imp_targets, inv_targets = _extract_edges(parsed, module_to_path)
        meta["imported_paths"] = sorted(imp_targets)
        meta["invoked_paths"] = sorted(inv_targets)
        new_cache_entries[rel_path] = meta

        if not rel_path.startswith("tests/"):
            non_test_invocations[rel_path] = inv_targets
        for tgt in imp_targets:
            imported_by.setdefault(tgt, set()).add(rel_path)
        for tgt in inv_targets:
            invoked_by.setdefault(tgt, set()).add(rel_path)

    cache_dirty = (
        bool(to_parse)
        or not cache_module_match
        or len(cached_entries) != len(new_cache_entries)
    )
    if cache_dirty:
        _save_ast_cache(
            cache_path,
            {
                "schema_version": _CACHE_SCHEMA_VERSION,
                "module_set_digest": module_set_digest,
                "entries": new_cache_entries,
            },
        )

    direct_lifecycle_map: dict[str, set[str]] = {
        p: {c for c in callers if _is_lifecycle_caller(c)}
        for p, callers in invoked_by.items()
    }
    transitive_map = _compute_transitive_lifecycle_callers(
        all_paths,
        non_test_invocations,
        direct_lifecycle_map,
    )

    records: list[OrganConsumptionRecord] = []
    counts: dict[str, int] = {
        TRUE_LIFECYCLE_CONSUMED: 0,
        CLI_WRAPPER_ONLY: 0,
        UNREALIZED_POTENTIAL: 0,
    }

    for rel_path in sorted(set(target_organs)):
        meta = new_cache_entries.get(rel_path)
        if meta is None:
            continue
        organ_id = _organ_id_from_rel(rel_path)
        subpackage = _subpackage_from_rel(rel_path)
        all_importers = tuple(sorted(imported_by.get(rel_path, ())))
        all_invokers = tuple(sorted(invoked_by.get(rel_path, ())))
        invoker_set = set(all_invokers)
        import_only_callers = tuple(
            sorted(c for c in all_importers if c not in invoker_set)
        )

        lc_callers = tuple(sorted(c for c in all_invokers if _is_lifecycle_caller(c)))
        trans_lc_callers = transitive_map.get(rel_path, ())
        cli_callers = tuple(sorted(c for c in all_importers if _is_cli_wrapper(c)))
        test_callers = tuple(sorted(c for c in all_importers if c.startswith("tests/")))
        other_callers = tuple(
            sorted(
                c
                for c in all_importers
                if not _is_lifecycle_caller(c)
                and not _is_cli_wrapper(c)
                and not c.startswith("tests/")
            )
        )

        is_direct = bool(lc_callers)
        is_trans = bool(trans_lc_callers)
        if is_direct or (include_transitive and is_trans):
            classification = TRUE_LIFECYCLE_CONSUMED
            recommended_action = "keep_active"
            suggested_surface = ""
        elif cli_callers:
            classification = CLI_WRAPPER_ONLY
            recommended_action = "wire_cli_into_lifecycle"
            suggested_surface = _infer_target_surface(subpackage, organ_id)
        else:
            classification = UNREALIZED_POTENTIAL
            recommended_action = "wire_into_lifecycle"
            suggested_surface = _infer_target_surface(subpackage, organ_id)

        counts[classification] += 1
        records.append(
            OrganConsumptionRecord(
                organ_id=organ_id,
                rel_path=rel_path,
                subpackage=subpackage,
                classification=classification,
                imported_by=all_importers,
                invoked_by=all_invokers,
                import_only_callers=import_only_callers,
                lifecycle_callers=lc_callers,
                transitive_lifecycle_callers=trans_lc_callers,
                cli_wrapper_callers=cli_callers,
                test_callers=test_callers,
                other_callers=other_callers,
                is_direct_lifecycle=is_direct,
                is_transitive_lifecycle=is_trans,
                public_symbols=tuple(meta.get("public_symbols", ())),
                has_decision_instrumentation=bool(
                    meta.get("has_decision_instrumentation", False)
                ),
                loc=int(meta.get("loc", 0)),
                stmt_count=int(meta.get("stmt_count", 0)),
                compost_eligible=False,
                recommended_action=recommended_action,
                suggested_target_surface=suggested_surface,
            )
        )

    backlog = build_highest_leverage_backlog(records, limit=None)
    digest = _compute_graph_digest(records)

    return LifecycleConsumptionReport(
        schema_version=_SCHEMA_VERSION,
        repo_root=str(root),
        generated_at_utc=_utc_now_iso(),
        include_transitive=include_transitive,
        lifecycle_caller_prefixes=LIFECYCLE_CALLER_PREFIXES,
        total_organs=len(records),
        counts=counts,
        records=tuple(records),
        command_wrappers=tuple(sorted(set(command_wrappers))),
        highest_leverage_unconsumed=tuple(backlog),
        parse_errors=tuple(parse_errors),
        graph_digest=digest,
    )


def find_cli_wrapper_only_organs(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> list[OrganConsumptionRecord]:
    """Return all organs classified as ``CLI_WRAPPER_ONLY``."""
    report = scan_lifecycle_consumption(
        repo_root, include_transitive=include_transitive
    )
    return [rec for rec in report.records if rec.classification == CLI_WRAPPER_ONLY]
