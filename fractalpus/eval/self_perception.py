"""Wave-boundary collective self-perception snapshotter.

Maps live organs across a repository, computes caller counts and utilization
versus ``UNREALIZED_POTENTIAL``, and computes prior-art overlap receipts by
cleanly bridging ``fractalpus.eval.prior_art_gate`` when available.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.pilots.unhollow.unhollow_engine import (
    DEFAULT_SKIP_DIRS,
    UnhollowEngine,
    _iter_python_files,
    _path_to_module,
)


@dataclass(frozen=True)
class OrganPerceptionNode:
    """Self-perception record for a single discovered organ/module."""

    organ_name: str
    file_path: str
    domain: str
    caller_count: int
    hollow_stub_count: int
    status: str  # ACTIVE | UNDERUTILIZED | UNREALIZED_POTENTIAL
    capabilities: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_name": self.organ_name,
            "file_path": self.file_path,
            "domain": self.domain,
            "caller_count": self.caller_count,
            "hollow_stub_count": self.hollow_stub_count,
            "status": self.status,
            "capabilities": list(self.capabilities),
        }


@dataclass(frozen=True)
class PriorArtOverlapReceipt:
    """Receipt bridging prior-art gate verification for wave-boundary checks."""

    bridge_available: bool
    checked_documents: int
    passed: bool
    citation_count: int
    violations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bridge_available": self.bridge_available,
            "checked_documents": self.checked_documents,
            "passed": self.passed,
            "citation_count": self.citation_count,
            "violations": list(self.violations),
        }


@dataclass
class SelfPerceptionSnapshot:
    """Collective wave-boundary self-perception snapshot."""

    root: str
    total_organs: int
    active_organs: int
    underutilized_organs: int
    unrealized_potential_organs: int
    utilization_ratio: float
    organs: list[OrganPerceptionNode] = field(default_factory=list)
    prior_art_receipt: PriorArtOverlapReceipt = field(
        default_factory=lambda: PriorArtOverlapReceipt(
            bridge_available=False,
            checked_documents=0,
            passed=True,
            citation_count=0,
        )
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "total_organs": self.total_organs,
            "active_organs": self.active_organs,
            "underutilized_organs": self.underutilized_organs,
            "unrealized_potential_organs": self.unrealized_potential_organs,
            "utilization_ratio": round(self.utilization_ratio, 4),
            "organs": [o.to_dict() for o in self.organs],
            "prior_art_receipt": self.prior_art_receipt.to_dict(),
        }


def _infer_capabilities(organ_name: str, file_path: str) -> tuple[str, ...]:
    tokens = set(organ_name.lower().replace("-", "_").split("_"))
    tokens.update(file_path.lower().replace("/", "_").replace(".py", "").split("_"))
    caps: list[str] = []
    if tokens & {"radar", "perception", "scan", "detect", "monitor", "audit", "unhollow"}:
        caps.append("perception")
    if tokens & {"dag", "belief", "graph", "voi", "planner", "plan", "synergy", "eval"}:
        caps.append("reasoning")
    if tokens & {"forge", "specialize", "shatter", "injector", "pilot", "cmd", "exec"}:
        caps.append("actuation")
    if tokens & {"scar", "ingestor", "quality", "gate", "verify", "guard"}:
        caps.append("governance")
    if not caps:
        caps.append("general")
    return tuple(sorted(set(caps)))


def compute_prior_art_receipt(
    documents: Sequence[str] | None = None,
) -> PriorArtOverlapReceipt:
    """Safely bridge ``fractalpus.eval.prior_art_gate`` if available."""
    docs = list(documents or ())
    try:
        from fractalpus.eval import prior_art_gate  # type: ignore[import-not-found]
    except ImportError:
        return PriorArtOverlapReceipt(
            bridge_available=False,
            checked_documents=len(docs),
            passed=True,
            citation_count=0,
            violations=(),
        )

    evaluator = getattr(prior_art_gate, "evaluate_markdown", None) or getattr(
        prior_art_gate, "verify_prior_art_markdown", None
    )
    if evaluator is None or not docs:
        return PriorArtOverlapReceipt(
            bridge_available=True,
            checked_documents=len(docs),
            passed=True,
            citation_count=0,
            violations=(),
        )

    total_citations = 0
    violations: list[str] = []
    all_passed = True
    for idx, doc in enumerate(docs):
        try:
            report = evaluator(doc)
        except (ValueError, TypeError, RuntimeError, OSError) as exc:  # pragma: no cover - defensive bridge
            all_passed = False
            violations.append(f"doc[{idx}]: {exc}")
            continue
        passed = bool(getattr(report, "passed", True))
        if not passed:
            all_passed = False
        cits = getattr(report, "citations", ())
        total_citations += len(cits) if isinstance(cits, Sequence) else 0
        for v in getattr(report, "violations", ()) or ():
            violations.append(str(v))

    return PriorArtOverlapReceipt(
        bridge_available=True,
        checked_documents=len(docs),
        passed=all_passed,
        citation_count=total_citations,
        violations=tuple(violations),
    )


def snapshot_self_perception(
    root: str | Path,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
    prior_art_docs: Sequence[str] | None = None,
) -> SelfPerceptionSnapshot:
    """Build a collective wave-boundary self-perception snapshot of ``root``."""
    root_path = Path(root).resolve()
    unhollow_report = UnhollowEngine(skip_dirs=skip_dirs).scan(root_path)
    stubs_by_file: dict[str, int] = defaultdict(int)
    for stub in unhollow_report.hollow_stubs:
        stubs_by_file[stub.file_path] += 1

    py_files = _iter_python_files(root_path, skip_dirs)
    file_by_module: dict[str, str] = {}
    module_by_file: dict[str, str] = {}
    trees: dict[str, ast.Module] = {}

    for py_file in py_files:
        rel = py_file.relative_to(root_path)
        rel_posix = rel.as_posix()
        if rel.name == "__init__.py" or rel.name.startswith("test_") or rel.name.endswith("_test.py"):
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel_posix)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        mod = _path_to_module(rel)
        if not mod:
            continue
        trees[rel_posix] = tree
        module_by_file[rel_posix] = mod
        file_by_module[mod] = rel_posix

    callers_by_file: dict[str, set[str]] = defaultdict(set)
    for rel_posix, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in file_by_module:
                        callers_by_file[file_by_module[alias.name]].add(rel_posix)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module in file_by_module
            ):
                callers_by_file[file_by_module[node.module]].add(rel_posix)

    organs: list[OrganPerceptionNode] = []
    active = 0
    underutilized = 0
    unrealized = 0

    for rel_posix in sorted(trees.keys()):
        mod = module_by_file[rel_posix]
        organ_name = mod.split(".")[-1]
        domain = mod.split(".")[0] if "." in mod else "root"
        caller_count = len(callers_by_file.get(rel_posix, set()) - {rel_posix})
        stub_count = stubs_by_file.get(rel_posix, 0)

        if caller_count == 0 or stub_count > 0:
            status = "UNREALIZED_POTENTIAL"
            unrealized += 1
        elif caller_count == 1:
            status = "UNDERUTILIZED"
            underutilized += 1
        else:
            status = "ACTIVE"
            active += 1

        organs.append(
            OrganPerceptionNode(
                organ_name=organ_name,
                file_path=rel_posix,
                domain=domain,
                caller_count=caller_count,
                hollow_stub_count=stub_count,
                status=status,
                capabilities=_infer_capabilities(organ_name, rel_posix),
            )
        )

    total = len(organs)
    util_ratio = (active + 0.5 * underutilized) / total if total > 0 else 1.0
    prior_art_receipt = compute_prior_art_receipt(prior_art_docs)

    return SelfPerceptionSnapshot(
        root=str(root_path),
        total_organs=total,
        active_organs=active,
        underutilized_organs=underutilized,
        unrealized_potential_organs=unrealized,
        utilization_ratio=util_ratio,
        organs=organs,
        prior_art_receipt=prior_art_receipt,
    )
