#!/usr/bin/env python3
"""AST-based Zero-Orphan Production Module Auditor.

Pure Python 3.10+ stdlib-safe wrapper around the canonical reachability graph
in ``scripts/check_organ_wiring.py``. Reports remaining unwired/unconsumed
production ``.py`` and ``.blood`` modules with ``zero_caller_production_orphans``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
ORPHAN_RULES = frozenset(
    {
        "unwired_organ",
        "unwired_blood_module",
        "unconsumed_organ",
        "autonomic_cli_only_shelfware",
    }
)


def _load_audit_organ_wiring():
    """Import ``audit_organ_wiring`` from ``scripts.check_organ_wiring`` safely."""
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    try:
        from scripts.check_organ_wiring import audit_organ_wiring

        return audit_organ_wiring
    except ImportError:
        sibling = Path(__file__).resolve().parent / "check_organ_wiring.py"
        spec = importlib.util.spec_from_file_location("_fractalpus_check_organ_wiring", sibling)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load {sibling}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.audit_organ_wiring


def run_orphan_sweep_audit(
    repo_root: str | Path = ".",
    *,
    emit_ledger: bool = False,
) -> dict[str, Any]:
    """Run full-repo AST orphan sweep using ``check_organ_wiring`` semantics."""
    root = Path(repo_root).resolve()
    audit_organ_wiring = _load_audit_organ_wiring()
    wiring_report = audit_organ_wiring(
        root,
        full_audit=True,
        emit_ledger=emit_ledger,
    )

    orphans: list[dict[str, str]] = []
    seen_files: set[tuple[str, str]] = set()
    for finding in wiring_report.get("findings", ()):
        rule = str(finding.get("rule", ""))
        if rule not in ORPHAN_RULES:
            continue
        file_path = str(finding.get("file", ""))
        message = str(finding.get("message", ""))
        key = (file_path, rule)
        if key in seen_files:
            continue
        seen_files.add(key)
        orphans.append(
            {
                "file": file_path,
                "rule": rule,
                "message": message,
            }
        )

    parse_errors = list(wiring_report.get("parse_errors", ()))
    zero_caller_count = len(orphans)
    counts = dict(wiring_report.get("counts", {}))
    counts["zero_caller_production_orphans"] = zero_caller_count
    passed = zero_caller_count == 0 and len(parse_errors) == 0

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "zero_caller_production_orphans": zero_caller_count,
        "orphans": orphans,
        "parse_errors": parse_errors,
        "passed": passed,
        "counts": counts,
    }


def _format_text(report: dict[str, Any]) -> str:
    status = "OK" if report["passed"] else "FAIL"
    lines = [
        (
            f"{status}: zero_caller_production_orphans={report['zero_caller_production_orphans']} "
            f"parse_errors={len(report['parse_errors'])}"
        )
    ]
    for item in report["orphans"]:
        lines.append(f"  [{item['rule']}] {item['file']} - {item['message']}")
    for err in report["parse_errors"]:
        lines.append(f"  [parse_error] {err.get('file', '')} - {err.get('error', '')}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit production .py/.blood modules for zero-caller orphans.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root to scan (default: .).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the audit report as JSON.",
    )
    parser.add_argument(
        "--no-ledger",
        dest="no_ledger",
        action="store_true",
        default=True,
        help="Skip emitting capability ledger receipts (default: True).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run_orphan_sweep_audit(
        repo_root=args.repo_root,
        emit_ledger=not args.no_ledger,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_text(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
