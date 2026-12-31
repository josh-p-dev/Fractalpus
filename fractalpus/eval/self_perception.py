# cli-only-intentional: reason=pure eval snapshotter invoked by CLI/tests and wave-boundary checks; runtime seam wiring tracked separately expiry=2027-06-30
"""Wave-boundary collective self-perception snapshotter.

Maps live organs across a repository, computes caller counts and utilization
versus ``UNREALIZED_POTENTIAL``, and computes prior-art overlap receipts by
cleanly bridging ``fractalpus.eval.prior_art_gate`` when available.
"""

from __future__ import annotations

import ast
import math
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

_VALID_ORGAN_STATUSES: frozenset[str] = frozenset(
    {"ACTIVE", "UNDERUTILIZED", "UNREALIZED_POTENTIAL"}
)


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _require_finite_ratio(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a finite number in [0.0, 1.0]")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(f"{field_name} must be a finite number in [0.0, 1.0]")
    return numeric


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

    def __post_init__(self) -> None:
        _require_non_empty_str(self.organ_name, "organ_name")
        _require_non_empty_str(self.file_path, "file_path")
        _require_non_empty_str(self.domain, "domain")
        _require_non_negative_int(self.caller_count, "caller_count")
        _require_non_negative_int(self.hollow_stub_count, "hollow_stub_count")
        if not isinstance(self.status, str) or self.status not in _VALID_ORGAN_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(_VALID_ORGAN_STATUSES)}, got {self.status!r}"
            )
        if not isinstance(self.capabilities, tuple) or any(
            not isinstance(c, str) or not c.strip() for c in self.capabilities
        ):
            raise ValueError("capabilities must be a tuple of non-empty strings")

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

    def __post_init__(self) -> None:
        if not isinstance(self.bridge_available, bool):
            raise TypeError("bridge_available must be a bool")
        if not isinstance(self.passed, bool):
            raise TypeError("passed must be a bool")
        _require_non_negative_int(self.checked_documents, "checked_documents")
        _require_non_negative_int(self.citation_count, "citation_count")
        if not isinstance(self.violations, tuple) or any(
            not isinstance(v, str) for v in self.violations
        ):
            raise ValueError("violations must be a tuple of strings")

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

    def __post_init__(self) -> None:
        _require_non_empty_str(self.root, "root")
        _require_non_negative_int(self.total_organs, "total_organs")
        _require_non_negative_int(self.active_organs, "active_organs")
        _require_non_negative_int(self.underutilized_organs, "underutilized_organs")
        _require_non_negative_int(
            self.unrealized_potential_organs, "unrealized_potential_organs"
        )
        self.utilization_ratio = _require_finite_ratio(
            self.utilization_ratio, "utilization_ratio"
        )
        if not isinstance(self.organs, list) or any(
            not isinstance(o, OrganPerceptionNode) for o in self.organs
        ):
            raise ValueError("organs must be a list of OrganPerceptionNode instances")
        if not isinstance(self.prior_art_receipt, PriorArtOverlapReceipt):
            raise TypeError(
                "prior_art_receipt must be a PriorArtOverlapReceipt instance"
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
    if documents is None:
        docs: list[str] = []
    elif isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
        raise ValueError("documents must be a sequence of strings or None")
    else:
        docs = []
        for idx, doc in enumerate(documents):
            if not isinstance(doc, str):
                raise TypeError(f"documents[{idx}] must be a string")
            docs.append(doc)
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
    if isinstance(root, str):
        if not root.strip():
            raise ValueError("root must be a non-empty path")
    elif not isinstance(root, Path):
        raise TypeError("root must be a str or Path")
    root_path = Path(root).resolve()
    if not root_path.exists():
        raise FileNotFoundError(f"root path does not exist: {root_path}")
    if not root_path.is_dir():
        raise NotADirectoryError(f"root path is not a directory: {root_path}")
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
