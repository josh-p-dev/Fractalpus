"""Layer 3 cell: core ``audit_organ_wiring`` and ``audit_cli_shelfware`` engines."""

from __future__ import annotations

import ast
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .blood_native_cell import (
    _check_blood_file_wiring,
    _check_rs_file_wiring,
    _normalize_changed_files,
    discover_blood_workspace,
)
from .entrypoint_tests_cell import (
    _check_blood_live_entrypoint_test,
    _check_python_live_entrypoint_test,
    _collect_live_python_runtime_sources,
    _has_real_downstream_consumption,
    _is_cellular_python_wired_blood_crate,
)
from .exemptions_cell import (
    parse_cli_only_exemption,
    parse_wiring_exemption,
)
from .git_ledger_cell import (
    _discover_removed_wiring_targets,
    _emit_gate_ledger_receipt,
    _git_changed_files,
    _read_invoked_counts,
)
from .policy_constants_cell import (
    _EXCLUDED_BLOOD_DIRS,
    _SUGGESTED_LIVE_SEAMS,
    SCHEMA_VERSION,
    _is_cli_shelfware_candidate,
    _is_static_exempt_python,
    _is_test_rel_path,
    _iter_files_pruned,
    _path_to_module_id,
)
from .python_graph_cell import _build_python_graph
from .static_scanners_cell import (
    scan_ledger_provenance,
    scan_sys_modules_dead_wiring,
)


def audit_organ_wiring(
    repo_root: Path,
    *,
    diff_base: str | None = None,
    changed_files: Sequence[str] | None = None,
    full_audit: bool = False,
    today: date | None = None,
    emit_ledger: bool = True,
    _executor_cls: Any = None,
) -> dict[str, Any]:
    """Run fail-closed Must-Be-Wired wiring audit (diff-scoped or full-repo)."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()
    use_diff = (not full_audit) and (bool(diff_base) or changed_files is not None)
    mode = "diff_gate" if use_diff else "full_audit"

    changed_status: dict[str, str] = {}
    diff_error: str | None = None
    if mode == "diff_gate":
        if changed_files is not None:
            changed_status = _normalize_changed_files(root, changed_files)
        elif diff_base:
            changed_status, diff_error = _git_changed_files(root, diff_base)

    target_hint: set[str] | None = None
    full_ep_targets: set[str] = set()
    recheck_py_organs: set[str] = set()
    recheck_blood_dirs: set[str] = set()
    has_blood_changes = True
    if mode == "diff_gate":
        if diff_base and not diff_error:
            recheck_py_organs, recheck_blood_dirs = _discover_removed_wiring_targets(
                root, diff_base, changed_status
            )
        changed_py_organs = {
            _path_to_module_id(rel)
            for rel in changed_status
            if rel.startswith("fractalpus/")
            and rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and _is_static_exempt_python(rel) is None
        }
        changed_py_organs.discard("")
        # Newly added organs ("A") run Rule 3 against all live entrypoints invoking them.
        full_ep_targets = {
            _path_to_module_id(rel)
            for rel, st in changed_status.items()
            if st == "A"
            and rel.startswith("fractalpus/")
            and rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and _is_static_exempt_python(rel) is None
        }
        full_ep_targets.discard("")
        target_hint = changed_py_organs | recheck_py_organs
        has_blood_changes = bool(recheck_blood_dirs) or any(
            rel.startswith("fractalpus-native/") and not _is_test_rel_path(rel)
            for rel in changed_status
        )

    py_graph = (
        _build_python_graph(
            root,
            target_organs_hint=target_hint,
            compute_rule24=(mode == "full_audit"),
            full_entrypoints_for=full_ep_targets if mode == "diff_gate" else None,
            _executor_cls=_executor_cls,
        )
        if (target_hint is None or target_hint)
        else {
            "py_organs": {},
            "active_hooks": set(),
            "entrypoint_roots": set(),
            "reachable_from": {},
            "reverse_consumers": defaultdict(set),
            "bindings_by_consumer": {},
            "consumed_by_consumer": {},
            "consumed_symbols_by_consumer": {},
            "reexports_by_consumer": {},
            "registered_cells": set(),
            "trees": {},
            "rel_paths": {},
            "sources": {},
            "parse_errors": [],
            "rule24_findings": [],
            "rule24_computed": False,
        }
    )
    blood = (
        discover_blood_workspace(root)
        if has_blood_changes
        else {"crates": {}, "members": set(), "cli_closure": set(), "consumed_crates": set()}
    )
    invoked_counts = _read_invoked_counts(root) if (mode == "full_audit" or target_hint or has_blood_changes) else {}

    findings: list[dict[str, Any]] = []
    exemptions: list[dict[str, Any]] = []
    organs_report: list[dict[str, Any]] = []

    if diff_error:
        findings.append(
            {
                "rule": "diff_base_unavailable",
                "file": "",
                "line": 0,
                "message": f"Fail-closed: unable to compute git diff against {diff_base!r}: {diff_error}",
                "remediation": "Ensure git ref exists (e.g. git fetch origin main) or pass a valid --diff-base.",
            }
        )

    # Determine in-scope Python organs & scan files
    py_organs: dict[str, str] = py_graph["py_organs"]
    if mode == "diff_gate":
        target_py_organs = {
            mod_id: rel
            for mod_id, rel in py_organs.items()
            if rel in changed_status or mod_id in recheck_py_organs
        }
        rule24_files = [
            rel
            for rel in sorted(changed_status)
            if rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and rel.startswith(("hooks/", "scripts/", "fractalpus/"))
        ]
        candidate_py_tests = [
            rel for rel in sorted(changed_status) if rel.startswith("tests/") and rel.endswith(".py")
        ]
        candidate_blood_tests = [
            rel
            for rel in sorted(changed_status)
            if rel.startswith("fractalpus-native/") and _is_test_rel_path(rel) and rel.endswith(".blood")
        ]
    else:
        target_py_organs = dict(py_organs)
        rule24_files = sorted(py_graph["rel_paths"].values())
        tests_dir = root / "tests"
        candidate_py_tests = [
            p.relative_to(root).as_posix()
            for p in _iter_files_pruned(tests_dir, suffix=".py")
        ]
        native_dir = root / "fractalpus-native"
        candidate_blood_tests = [
            p.relative_to(root).as_posix()
            for p in _iter_files_pruned(
                native_dir,
                suffix="_tests.blood",
                excluded_dirs=_EXCLUDED_BLOOD_DIRS,
            )
        ]

    # Evaluate Python organs (RULE 1 + Pillar 6 + RULE 3)
    for mod_id, rel in sorted(target_py_organs.items()):
        static_ex = _is_static_exempt_python(rel)
        if static_ex:
            exemptions.append({"organ_id": mod_id, "file": rel, "reason": static_ex})
            continue

        src = py_graph["sources"].get(mod_id, "")
        ex = parse_wiring_exemption(src, today_date)
        if ex:
            if ex["status"] == "valid":
                exemptions.append({"organ_id": mod_id, "file": rel, **ex})
                continue
            rule = "expired_wiring_exemption" if ex["status"] == "expired" else "malformed_wiring_exemption"
            findings.append(
                {
                    "rule": rule,
                    "file": rel,
                    "line": ex["line"],
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Expired # wiring-exempt (expiry={ex['expiry']} < {ex['today']})."
                        if ex["status"] == "expired"
                        else "Malformed # wiring-exempt comment; required format: # wiring-exempt: reason=<...> expiry=YYYY-MM-DD."
                    ),
                    "remediation": "Wire the organ into a default-ON live entrypoint with real downstream consumption.",
                }
            )
            continue

        entrypoints = py_graph["reachable_from"].get(mod_id, [])
        wired = bool(entrypoints)
        consumed = _has_real_downstream_consumption(mod_id, py_graph) if wired else False
        invoked = invoked_counts.get(mod_id, 0) + invoked_counts.get(f"organ:{Path(rel).stem}", 0)
        classification = (
            "ACTIVE"
            if invoked > 0
            else ("UNREALIZED_POTENTIAL" if wired else "INTEGRATION_GAP")
        )
        organs_report.append(
            {
                "organ_id": mod_id,
                "layer": "python",
                "file": rel,
                "wired": wired,
                "consumed": consumed,
                "reachable_from": entrypoints,
                "invoked": invoked,
                "classification": classification,
                "compost_eligible": False,
            }
        )

        if not wired:
            findings.append(
                {
                    "rule": "unwired_organ",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Organ {mod_id!r} is not statically reachable from any live non-test entrypoint "
                        "(INTEGRATION_GAP — never compost/delete on invoked==0)."
                    ),
                    "remediation": "Wire into hooks.json, fractalpus/bus, fractalpus/cli+commands, mcp_server, autopilot, consolidation, or bootstrap.",
                }
            )
        elif not consumed:
            findings.append(
                {
                    "rule": "static_import_theater",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Organ {mod_id!r} is statically imported from {entrypoints} but has no real "
                        "downstream consumption (unused import, TYPE_CHECKING-only, or discarded swallowed call)."
                    ),
                    "remediation": "Consume its return value or alter downstream state at a real live callsite.",
                }
            )
        elif mode == "diff_gate" and _is_cli_shelfware_candidate(rel):
            cli_ex = parse_cli_only_exemption(src, today_date)
            if cli_ex:
                if cli_ex["status"] == "valid":
                    exemptions.append({"organ_id": mod_id, "file": rel, "kind": "cli-only-intentional", **cli_ex})
                else:
                    msg = (
                        f"Expired # cli-only-intentional annotation on {mod_id!r} "
                        f"(expiry={cli_ex['expiry']} < {cli_ex['today']}). "
                        f"Wire into a live runtime seam ({', '.join(_SUGGESTED_LIVE_SEAMS)})."
                        if cli_ex["status"] == "expired"
                        else (
                            f"Malformed # cli-only-intentional annotation on {mod_id!r}; "
                            "required format: # cli-only-intentional: reason=<...> expiry=YYYY-MM-DD. "
                            f"Or wire into a live runtime seam ({', '.join(_SUGGESTED_LIVE_SEAMS)})."
                        )
                    )
                    findings.append(
                        {
                            "rule": "cli_only_autonomic_shelfware",
                            "file": rel,
                            "line": cli_ex["line"],
                            "organ_id": mod_id,
                            "classification": "INTEGRATION_GAP",
                            "message": msg,
                            "remediation": (
                                "Wire into a live runtime seam: "
                                + ", ".join(_SUGGESTED_LIVE_SEAMS)
                                + ", or fix the # cli-only-intentional: reason=... expiry=YYYY-MM-DD annotation."
                            ),
                        }
                    )
            else:
                runtime_roots = py_graph.get("runtime_reachable_no_cli", {}).get(mod_id, [])
                if not runtime_roots:
                    findings.append(
                        {
                            "rule": "cli_only_autonomic_shelfware",
                            "file": rel,
                            "line": 1,
                            "organ_id": mod_id,
                            "classification": "INTEGRATION_GAP",
                            "message": (
                                f"Autonomic runtime module {mod_id!r} only has CLI/test callers "
                                f"({entrypoints}) with zero live runtime seam callers. "
                                f"Wire into one of: {', '.join(_SUGGESTED_LIVE_SEAMS)}."
                            ),
                            "remediation": (
                                "Wire into a live runtime seam ("
                                + ", ".join(_SUGGESTED_LIVE_SEAMS)
                                + "), or add an explicit # cli-only-intentional: reason=... expiry=YYYY-MM-DD annotation."
                            ),
                        }
                    )

        # RULE 3: Newly added organs require a live-entrypoint behavioral test.
        if mode == "diff_gate" and changed_status.get(rel) == "A" and wired:
            consumers = py_graph["reverse_consumers"].get(mod_id, set())
            if not _check_python_live_entrypoint_test(
                root, mod_id, entrypoints, consumers, candidate_py_tests
            ):
                findings.append(
                    {
                        "rule": "missing_live_entrypoint_test",
                        "file": rel,
                        "line": 1,
                        "organ_id": mod_id,
                        "classification": "INTEGRATION_GAP",
                        "message": (
                            f"New organ {mod_id!r} has no diff-touched test under tests/ invoking its "
                            f"live entrypoint ({entrypoints}) with behavioral assertions."
                        ),
                        "remediation": "Add a test under tests/ that invokes the live entrypoint/consumer and asserts downstream behavior.",
                    }
                )

    # Evaluate Blood native crates (RULE 1 + Pillar 6 + RULE 3)
    crates = blood["crates"]
    live_py_sources: list[tuple[str, str]] | None = None
    for rel_dir, info in sorted(crates.items()):
        pkg_rel = info["rel_path"]
        prefix = "fractalpus-native/" if rel_dir == "." else f"fractalpus-native/{rel_dir}/"
        if mode == "diff_gate":
            touched_paths = [
                p
                for p in changed_status
                if p == pkg_rel or (rel_dir != "." and p.startswith(prefix) and not _is_test_rel_path(p))
            ]
            if not touched_paths and rel_dir not in recheck_blood_dirs:
                continue
            is_new_crate = changed_status.get(pkg_rel) == "A"
        else:
            is_new_crate = False

        is_formal_verify_wired = bool(info.get("is_formal_verify") and info["in_workspace"])
        workspace_cli_wired = bool(
            info["in_workspace"]
            and (rel_dir in blood["cli_closure"] or rel_dir == "." or is_formal_verify_wired)
        )
        is_cellular_python_wired = False
        if not workspace_cli_wired and rel_dir != ".":
            if live_py_sources is None:
                live_py_sources = _collect_live_python_runtime_sources(root, py_graph)
            is_cellular_python_wired = _is_cellular_python_wired_blood_crate(
                root, rel_dir, info["crate_name"], live_py_sources
            )
        wired = workspace_cli_wired or is_cellular_python_wired
        consumed = (
            (rel_dir in blood["consumed_crates"])
            or is_formal_verify_wired
            or is_cellular_python_wired
        )
        invoked = invoked_counts.get(info["organ_id"], 0) + invoked_counts.get(info["crate_name"], 0)
        classification = (
            "ACTIVE"
            if invoked > 0
            else ("UNREALIZED_POTENTIAL" if wired else "INTEGRATION_GAP")
        )
        organs_report.append(
            {
                "organ_id": info["organ_id"],
                "layer": "blood_native",
                "file": pkg_rel,
                "wired": wired,
                "consumed": consumed,
                "in_workspace": info["in_workspace"],
                "in_cli_closure": rel_dir in blood["cli_closure"],
                "cellular_python_wired": is_cellular_python_wired,
                "invoked": invoked,
                "classification": classification,
                "compost_eligible": False,
            }
        )
        if not wired:
            findings.append(
                {
                    "rule": "unwired_blood_crate",
                    "file": pkg_rel,
                    "line": 1,
                    "organ_id": info["organ_id"],
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Blood crate {info['crate_name']!r} is not wired in both "
                        "fractalpus-native/workspace.blood and cli/package.blood dependency closure."
                    ),
                    "remediation": "Add crate to workspace.blood members[] and depend/dispatch from cli/package.blood + cli/main.blood.",
                }
            )
        elif not consumed:
            findings.append(
                {
                    "rule": "static_import_theater",
                    "file": pkg_rel,
                    "line": 1,
                    "organ_id": info["organ_id"],
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Blood crate {info['crate_name']!r} is listed in package.blood deps "
                        "but never invoked in non-test consumer .blood source."
                    ),
                    "remediation": "Dispatch or invoke the crate from cli/main.blood or its consuming crate.",
                }
            )
        if is_new_crate and wired and not _check_blood_live_entrypoint_test(
            root, info["crate_name"], rel_dir, candidate_blood_tests
        ):
                findings.append(
                    {
                        "rule": "missing_live_entrypoint_test",
                        "file": pkg_rel,
                        "line": 1,
                        "organ_id": info["organ_id"],
                        "classification": "INTEGRATION_GAP",
                        "message": (
                            f"New Blood crate {info['crate_name']!r} has no diff-touched *_tests.blood "
                            "exercising it."
                        ),
                        "remediation": "Add a *_tests.blood test exercising the crate entrypoint/dispatch.",
                    }
                )

    # Per-file check for changed .rs and standalone .blood production modules in diff_gate mode.
    if mode == "diff_gate":
        for rel in sorted(changed_status):
            if rel.endswith(".rs") and not _is_test_rel_path(rel) and (root / rel).is_file():
                rs_res = _check_rs_file_wiring(root, rel)
                if rs_res["exempt"]:
                    exemptions.append({"organ_id": rs_res["organ_id"], "file": rel, "reason": "rust_entry_or_test"})
                    continue
                classification = "UNREALIZED_POTENTIAL" if rs_res["wired"] else "INTEGRATION_GAP"
                organs_report.append(
                    {
                        "organ_id": rs_res["organ_id"],
                        "layer": "rust",
                        "file": rel,
                        "wired": rs_res["wired"],
                        "consumed": rs_res["consumed"],
                        "invoked": 0,
                        "classification": classification,
                        "compost_eligible": False,
                    }
                )
                if not rs_res["wired"]:
                    findings.append(
                        {
                            "rule": "unwired_rust_module",
                            "file": rel,
                            "line": 1,
                            "organ_id": rs_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Rust module {rel!r} is not declared via mod/pub mod in its crate.",
                            "remediation": "Declare `mod <name>;` / `pub mod <name>;` and consume it from crate lib.rs/main.rs.",
                        }
                    )
                elif not rs_res["consumed"]:
                    findings.append(
                        {
                            "rule": "static_import_theater",
                            "file": rel,
                            "line": 1,
                            "organ_id": rs_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Rust module {rel!r} is declared but never used or re-exported in its crate.",
                            "remediation": "Use or `pub mod` re-export the module from its crate entrypoint.",
                        }
                    )
            elif (
                rel.endswith(".blood")
                and not _is_test_rel_path(rel)
                and (root / rel).is_file()
            ):
                b_res = _check_blood_file_wiring(root, rel)
                if b_res["exempt"]:
                    continue
                if not b_res["wired"]:
                    organs_report.append(
                        {
                            "organ_id": b_res["organ_id"],
                            "layer": "blood_native",
                            "file": rel,
                            "wired": False,
                            "consumed": False,
                            "invoked": 0,
                            "classification": "INTEGRATION_GAP",
                            "compost_eligible": False,
                        }
                    )
                    findings.append(
                        {
                            "rule": "unwired_blood_module",
                            "file": rel,
                            "line": 1,
                            "organ_id": b_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Blood module {rel!r} is not referenced by any non-test .blood consumer.",
                            "remediation": "Import or dispatch this module from main.blood, lib.blood, or a live crate consumer.",
                        }
                    )

    # RULE 2 + RULE 4 across in-scope Python files
    extra_parse_errors: list[dict[str, str]] = []
    if py_graph.get("rule24_computed"):
        findings.extend(py_graph.get("rule24_findings", ()))
    else:
        sources_map = py_graph.get("sources", {})
        trees_map = py_graph.get("trees", {})
        rel_paths_map = py_graph.get("rel_paths", {})
        for rel in rule24_files:
            mod_id = _path_to_module_id(rel)
            cache_matches = rel_paths_map.get(mod_id) == rel
            src = sources_map.get(mod_id) if cache_matches else None
            cached_tree = trees_map.get(mod_id) if cache_matches else None
            if src is None:
                full = root / rel
                if not full.is_file():
                    continue
                try:
                    src = full.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    extra_parse_errors.append({"file": rel, "error": str(exc)})
                    continue
            try:
                if cached_tree is None:
                    cached_tree = ast.parse(src, filename=rel)
                findings.extend(scan_sys_modules_dead_wiring(src, rel, tree=cached_tree))
                findings.extend(scan_ledger_provenance(src, rel, tree=cached_tree))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                extra_parse_errors.append({"file": rel, "error": str(exc)})

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    parse_errors = (
        [e for e in py_graph["parse_errors"] if e["file"] in changed_status]
        if mode == "diff_gate"
        else list(py_graph["parse_errors"])
    )
    seen_parse_files = {e["file"] for e in parse_errors}
    for err in extra_parse_errors:
        if err["file"] not in seen_parse_files:
            parse_errors.append(err)
            seen_parse_files.add(err["file"])
    passed = not findings and not parse_errors
    latency_ms = (time.perf_counter() - t0) * 1000.0

    if emit_ledger:
        _emit_gate_ledger_receipt(
            root,
            passed=passed,
            violations_blocked=len(findings),
            mode=mode,
            latency_ms=latency_ms,
        )

    counts = {
        "organs_checked": len(organs_report),
        "wired_and_consumed": sum(1 for o in organs_report if o["wired"] and o["consumed"]),
        "integration_gaps": sum(1 for o in organs_report if o["classification"] == "INTEGRATION_GAP"),
        "unrealized_potential": sum(
            1 for o in organs_report if o["classification"] == "UNREALIZED_POTENTIAL"
        ),
        "active": sum(1 for o in organs_report if o["classification"] == "ACTIVE"),
        "exemptions": len(exemptions),
        "findings": len(findings),
        "parse_errors": len(parse_errors),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "diff_base": diff_base if mode == "diff_gate" else None,
        "repo_root": str(root),
        "passed": passed,
        "latency_ms": round(latency_ms, 2),
        "counts": counts,
        "findings": findings,
        "parse_errors": parse_errors,
        "exemptions": exemptions,
        "organs": organs_report,
    }


def audit_cli_shelfware(
    repo_root: Path,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Scan the whole repo for CLI-only autonomic shelfware modules."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()
    py_graph = _build_python_graph(root, compute_rule24=False, edges_only=True)
    runtime_reachable_no_cli = py_graph.get("runtime_reachable_no_cli", {})
    shelfware_modules: list[dict[str, Any]] = []
    for mod_id, rel in sorted(py_graph["py_organs"].items()):
        if not _is_cli_shelfware_candidate(rel):
            continue
        if _is_static_exempt_python(rel) is not None:
            continue
        src = py_graph["sources"].get(mod_id, "")
        w_ex = parse_wiring_exemption(src, today_date)
        if w_ex and w_ex["status"] == "valid":
            continue
        cli_ex = parse_cli_only_exemption(src, today_date)
        if cli_ex and cli_ex["status"] == "valid":
            continue
        entrypoints = py_graph["reachable_from"].get(mod_id, [])
        runtime_roots = runtime_reachable_no_cli.get(mod_id, [])
        if not runtime_roots:
            shelfware_modules.append(
                {
                    "organ_id": mod_id,
                    "file": rel,
                    "reachable_from": entrypoints,
                    "suggested_seams": list(_SUGGESTED_LIVE_SEAMS),
                }
            )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "audit_cli_shelfware",
        "repo_root": str(root),
        "count": len(shelfware_modules),
        "latency_ms": round(latency_ms, 2),
        "shelfware_modules": shelfware_modules,
    }
