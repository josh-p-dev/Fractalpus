"""Anti-sandbagging and learned-helplessness auditor with 4-System Frontier Inquisitor.

Thin pure-Python 3.10+ stdlib compatibility facade over dynamically discovered
cells in ``fractalpus.auditor_cells`` plus default-ON 4-System Frontier-Intelligence
Semantic Sandbag Inquisitor (``fractalpus.quality.frontier_sandbag_inquisitor``).
Preserves public and private symbol exports, CLI behavior, and zero-``PYTHONPATH``
execution with zero ``sys.path`` mutations.
"""
from __future__ import annotations

# ruff: noqa: F822

from collections.abc import Sequence
import importlib.util
import json
import os
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_SKIP_DUNDERS = frozenset(
    {
        "__name__",
        "__doc__",
        "__package__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
        "__builtins__",
        "__all__",
    }
)


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if (
        existing is not None
        and pathlib.Path(getattr(existing, "__file__", "")).resolve()
        == init_path.resolve()
    ):
        return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_auditor_cells() -> Any:
    """Bootstrap ``fractalpus.auditor_cells`` with active facade binding."""
    fp_init = _THIS_DIR / "__init__.py"
    if fp_init.is_file() and "fractalpus" not in sys.modules:
        _load_pkg_init("fractalpus", fp_init)

    import fractalpus.auditor_cells as cells_mod

    cells_mod.set_facade_module(sys.modules.get(__name__))
    return cells_mod


_CELLS_MOD = _bootstrap_auditor_cells()

for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in _SKIP_DUNDERS:
            continue
        globals().setdefault(_sym_name, _sym_val)

from fractalpus.auditor_cells.cap_eradication_gate import (  # noqa: E402
    CAP_ERADICATION_DETECTOR as CAP_ERADICATION_DETECTOR,
    CapEradicationFinding as CapEradicationFinding,
    CapEradicationReport as CapEradicationReport,
    format_cap_diagnostics as format_cap_diagnostics,
    scan_cap_eradication as scan_cap_eradication,
)
from fractalpus.quality.frontier_sandbag_inquisitor import (  # noqa: E402
    BLADE_1_HOLLOW_COMPLIANCE as BLADE_1_HOLLOW_COMPLIANCE,
    BLADE_2_SECOND_ORDER_CONSEQUENCES as BLADE_2_SECOND_ORDER_CONSEQUENCES,
    SEVEN_NOUL_PACK as SEVEN_NOUL_PACK,
    DualBladeVerdict as DualBladeVerdict,
    FrontierInquisitionResult as FrontierInquisitionResult,
    build_dual_blade_verdicts as build_dual_blade_verdicts,
    inquire_repo as inquire_repo,
    run_frontier_inquisition,
)

_CELL_AUDIT_REPO = _CELLS_MOD.resolve_symbol("audit_repo")
_CELL_BUILD_PARSER = _CELLS_MOD.resolve_symbol("_build_parser")
_CELL_MAIN = _CELLS_MOD.resolve_symbol("main")


def emit_anti_sandbag_telemetry(
    result: dict[str, Any],
    *,
    ledger_path: pathlib.Path | str | None = None,
    execution_id: str | None = None,
    elapsed_ms: float = 0.0,
) -> dict[str, Any] | None:
    """Emit capability ledger telemetry for an anti-sandbag auditor run.

    Records ``detail={"outcome": "noop", ...}`` on clean zero-finding passes
    while preserving real finding/failure outcomes and counts otherwise.
    """
    if ledger_path is None:
        return None
    from fractalpus.octopus_reflexes.ledger import emit_organ_receipt

    passed = result.get("passed") is True
    summary = result.get("summary")
    summary_dict = summary if isinstance(summary, dict) else {}
    total_findings = int(summary_dict.get("total_findings") or 0)
    is_clean_noop = passed and total_findings == 0

    detail: dict[str, Any] = {
        "passed": passed,
        "total_findings": total_findings,
    }
    if is_clean_noop:
        detail["outcome"] = "noop"
    return emit_organ_receipt(
        ledger_path,
        organ="anti_sandbag_auditor",
        execution_id=execution_id or f"anti-sandbag:{'pass' if passed else 'fail'}:{total_findings}",
        elapsed_ms=elapsed_ms,
        effective=not is_clean_noop,
        detail=detail,
    )


def audit_repo(
    repo_root: pathlib.Path | str = ".",
    *,
    pcp_only: bool = False,
    target_paths: Sequence[pathlib.Path | str] | None = None,
    strict: bool = False,
    scan_python: bool = True,
    diff_base: str | None = None,
    frontier: bool = True,
    offline: bool = False,
    allow_live_network: bool | None = None,
    enable_astra: bool = True,
    ledger_path: pathlib.Path | str | None = None,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Run deterministic structural audit + default-ON 4-System Frontier Inquisitor."""
    deduped_targets: list[pathlib.Path | str] | None = None
    if target_paths is not None:
        seen_targets: set[str] = set()
        deduped_targets = []
        for raw_target in target_paths:
            key = str(raw_target)
            if key not in seen_targets:
                seen_targets.add(key)
                deduped_targets.append(raw_target)

    result = _CELL_AUDIT_REPO(
        repo_root,
        pcp_only=pcp_only,
        target_paths=deduped_targets,
        strict=strict,
        scan_python=scan_python,
        diff_base=diff_base,
    )
    if not isinstance(result, dict):
        raise ValueError("audit_repo cell backend must return a dict")
    if pcp_only or not frontier:
        result["intelligence_tier"] = "offline_structural_fallback_degraded"
        result["frontier_inquisition"] = None
        result["dual_blade_verdicts"] = build_dual_blade_verdicts(
            dossiers=(),
            suspects=(),
            scanned_files=0,
            full_semantic_pass=False,
            live_verified=False,
        )
        if ledger_path is not None:
            emit_anti_sandbag_telemetry(
                result,
                ledger_path=ledger_path,
                execution_id=execution_id,
            )
        return result

    eff_live = (
        (not offline and not bool(os.environ.get("PYTEST_CURRENT_TEST")))
        if allow_live_network is None
        else (bool(allow_live_network) and not offline)
    )
    inquisition = run_frontier_inquisition(
        repo_root,
        target_paths=deduped_targets,
        allow_live_network=eff_live,
        offline=offline or not eff_live,
        enable_astra=enable_astra,
    ).to_dict()
    if not isinstance(inquisition, dict):
        raise ValueError("frontier inquisition must return a dict")
    tier = inquisition.get("intelligence_tier")
    if not isinstance(tier, str) or not tier.strip():
        raise ValueError("frontier inquisition missing valid intelligence_tier")
    result["frontier_inquisition"] = inquisition
    result["intelligence_tier"] = tier
    result["dual_blade_verdicts"] = inquisition.get("dual_blade_verdicts", [])
    if ledger_path is not None:
        emit_anti_sandbag_telemetry(
            result,
            ledger_path=ledger_path,
            execution_id=execution_id,
        )
    return result


def _build_parser() -> Any:
    parser = _CELL_BUILD_PARSER()
    parser.add_argument(
        "--frontier",
        "--inquisitor",
        action="store_true",
        default=True,
        dest="frontier",
        help="Run the 4-System Frontier-Intelligence Semantic Sandbag Inquisitor (default: enabled).",
    )
    parser.add_argument(
        "--no-frontier",
        action="store_false",
        dest="frontier",
        help="Disable the 4-System Frontier Sandbag Inquisitor for deterministic-only CI.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Force offline structural fallback (explicitly marks intelligence_tier degraded).",
    )
    parser.add_argument(
        "--no-astra",
        action="store_true",
        help="Disable 1-pass Frontier gpt-6.3-astra escalation.",
    )
    parser.add_argument(
        "--cap-eradication-gate",
        action="store_true",
        dest="cap_eradication_gate",
        help="Run the fail-closed residual artificial-cap & silent-truncation gate on Python and Blood sources.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.cap_eradication_gate:
        report = scan_cap_eradication(
            args.repo,
            target_paths=args.targets,
        )
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_cap_diagnostics(report))
        return 0 if report.passed else 1
    if (
        args.consequential_gate
        or args.tdd_slop_guard
        or args.cellular_taste
        or args.diff_base is not None
    ):
        return int(_CELL_MAIN(argv))

    result = audit_repo(
        args.repo,
        pcp_only=args.pcp_only,
        target_paths=args.targets,
        strict=args.strict,
        scan_python=args.scan_python,
        diff_base=None,
        frontier=args.frontier,
        offline=args.offline,
        allow_live_network=False if args.offline else None,
        enable_astra=not args.no_astra,
    )
    passed = result.get("passed") is True
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if passed else "FAIL"
        summary = result.get("summary") or {}
        by_sev = summary.get("by_severity") or {}
        print(
            f"[anti_sandbag_auditor] {status} | tier={result.get('intelligence_tier')} "
            f"| findings={summary.get('total_findings', 0)} "
            f"| P0={by_sev.get('P0', 0)} "
            f"P1={by_sev.get('P1', 0)} "
            f"P2={by_sev.get('P2', 0)} "
            f"| topology_unlimited={result.get('topology_unlimited')}"
        )
    return 0 if passed else 1


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


# Preserve the monolith's wildcard surface, excluding new cell/bootstrap helpers.
__all__ = sorted(
    name for name in globals()
    if not name.startswith("_")
    and name not in {"HOSTED_JEV_ENDPOINT", "importlib", "json", "os", "pathlib", "sys"}
)

if __name__ == "__main__":
    raise SystemExit(main())
