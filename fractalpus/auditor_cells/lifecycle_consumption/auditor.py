"""Core dataclasses, repository scanner, and integration leverage backlog builder."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "rel_path": self.rel_path,
            "subpackage": self.subpackage,
            "classification": self.classification,
            "imported_by": list(self.imported_by),
            "invoked_by": list(self.invoked_by),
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


def scan_lifecycle_consumption(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> LifecycleConsumptionReport:
    """Scan ``repo_root`` and classify lifecycle consumption of every Fractalpus organ."""
    root = Path(repo_root).resolve()
    parse_errors: list[dict[str, str]] = []
    parsed_modules: dict[str, _ParsedModule] = {}
    module_to_path: dict[str, str] = {}
    command_wrappers: list[str] = []
    target_organs: list[str] = []

    py_files: list[Path] = []
    for scan_dir_name in _SCAN_ROOTS:
        scan_dir = root / scan_dir_name
        if not scan_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(scan_dir, topdown=True):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
            for fname in sorted(filenames):
                if fname.endswith(".py"):
                    py_files.append(Path(dirpath) / fname)

    for py_path in py_files:
        try:
            rel_path = py_path.relative_to(root).as_posix()
        except ValueError:
            continue

        if _is_cli_wrapper(rel_path):
            command_wrappers.append(rel_path)
        if _is_target_organ(rel_path):
            target_organs.append(rel_path)

        try:
            raw_bytes = py_path.read_bytes()
            source = raw_bytes.decode("utf-8")
            tree = ast.parse(source, filename=rel_path)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            parse_errors.append(
                {
                    "path": rel_path,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        mod_name, enclosing_pkg = _module_identity(rel_path)
        if mod_name:
            module_to_path[mod_name] = rel_path
        parsed_modules[rel_path] = _ParsedModule(
            rel_path=rel_path,
            module_name=mod_name,
            enclosing_package=enclosing_pkg,
            tree=tree,
            loc=_count_loc(source),
            stmt_count=_count_stmts(tree),
            public_symbols=_extract_public_symbols(tree),
            has_decision_instrumentation=_detect_decision_instrumentation(tree),
        )

    all_parsed_paths = sorted(parsed_modules)
    imported_by: dict[str, set[str]] = {p: set() for p in all_parsed_paths}
    invoked_by: dict[str, set[str]] = {p: set() for p in all_parsed_paths}
    non_test_imports: dict[str, set[str]] = {}

    for rel_path in all_parsed_paths:
        parsed = parsed_modules[rel_path]
        imp_targets, inv_targets = _extract_edges(parsed, module_to_path)
        if not rel_path.startswith("tests/"):
            non_test_imports[rel_path] = imp_targets
        for tgt in imp_targets:
            imported_by.setdefault(tgt, set()).add(rel_path)
        for tgt in inv_targets:
            invoked_by.setdefault(tgt, set()).add(rel_path)

    direct_lifecycle_map: dict[str, set[str]] = {
        p: {c for c in callers if _is_lifecycle_caller(c)}
        for p, callers in imported_by.items()
    }
    transitive_map = _compute_transitive_lifecycle_callers(
        all_parsed_paths,
        non_test_imports,
        direct_lifecycle_map,
    )

    records: list[OrganConsumptionRecord] = []
    counts: dict[str, int] = {
        TRUE_LIFECYCLE_CONSUMED: 0,
        CLI_WRAPPER_ONLY: 0,
        UNREALIZED_POTENTIAL: 0,
    }

    for rel_path in sorted(set(target_organs)):
        parsed = parsed_modules.get(rel_path)
        if parsed is None:
            continue
        organ_id = _organ_id_from_rel(rel_path)
        subpackage = _subpackage_from_rel(rel_path)
        all_importers = tuple(sorted(imported_by.get(rel_path, ())))
        all_invokers = tuple(sorted(invoked_by.get(rel_path, ())))

        lc_callers = tuple(sorted(c for c in all_importers if _is_lifecycle_caller(c)))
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
                lifecycle_callers=lc_callers,
                transitive_lifecycle_callers=trans_lc_callers,
                cli_wrapper_callers=cli_callers,
                test_callers=test_callers,
                other_callers=other_callers,
                is_direct_lifecycle=is_direct,
                is_transitive_lifecycle=is_trans,
                public_symbols=parsed.public_symbols,
                has_decision_instrumentation=parsed.has_decision_instrumentation,
                loc=parsed.loc,
                stmt_count=parsed.stmt_count,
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
