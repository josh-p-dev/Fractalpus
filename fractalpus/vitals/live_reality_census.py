# cli-only-intentional: reason=On-demand 10-check live-reality census CLI invoked by operators/CI (#8326) expiry=2027-07-01
"""Deterministic 10-check Live Reality Census engine."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.degraded_organ_healer import (
    extract_degraded_findings_from_census,
    run_degraded_organ_recovery,
    summarize_recovery_receipts,
)
from fractalpus.vitals.census_hook_probe import check_hooks_native_shell_execution

_MAX_NOTICES_BYTES = 1_048_576
_UTF8_BOM = b"\xef\xbb\xbf"
_DEAD_SWITCH_TARGETS = (
    "LIVE_CONSENT_MEMORY",
    "RECOVER_INTENT",
    "SMARTSCRIPTS_BOOTSTRAP",
    "CAPABILITY_COMPASS",
)
_DEAD_SWITCH_RE = re.compile(
    r"FRACTALPUS_ENABLE_(?:" + "|".join(_DEAD_SWITCH_TARGETS) + r")"
)
_VERSION_FILE_RE = re.compile(r"^(?P<name>.+)_v(?P<ver>\d+)\.[^.]+$")
_VERSION_DIR_RE = re.compile(r"^v(?P<ver>\d+)$")
_VERIFIED_STATUSES = frozenset({"verified", "effective", "passed"})
_FAILED_STATUSES = frozenset({"failed", "fail", "error"})
_OVERLAY_NESTED_CONTAINERS = (
    "selection_receipt",
    "pre_dispatch_binding",
    "routing_arm",
    "input_features",
    "selected",
)


def _extract_overlay_id_from_record(obj: dict[str, Any]) -> str:
    """Return a non-empty overlay_id from top-level or canonical nested containers."""
    raw = obj.get("overlay_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    for key in _OVERLAY_NESTED_CONTAINERS:
        nested = obj.get(key)
        if isinstance(nested, dict):
            nested_val = nested.get("overlay_id")
            if isinstance(nested_val, str) and nested_val.strip():
                return nested_val.strip()
    return ""


def _is_failed_capability_record(obj: dict[str, Any]) -> bool:
    """Return True when a capability or exec receipt record explicitly failed."""
    if obj.get("ok") is False:
        return True
    for key in ("status", "stage", "state", "event_type"):
        raw = obj.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _FAILED_STATUSES:
            return True
    raw_exit = obj.get("exit_code")
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) and raw_exit != 0:
        return True
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        meta_exit = meta.get("exit_code")
        if isinstance(meta_exit, int) and not isinstance(meta_exit, bool) and meta_exit != 0:
            return True
    return False


def _is_verified_capability_record(obj: dict[str, Any]) -> bool:
    """Return True only when a non-failed record carries genuine verification evidence."""
    if _is_failed_capability_record(obj):
        return False
    if obj.get("verified") is True:
        return True
    for key in ("status", "stage", "state", "event_type"):
        raw = obj.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _VERIFIED_STATUSES:
            return True
    eff_state = obj.get("effectiveness_state")
    return isinstance(eff_state, str) and eff_state.strip().lower() == "outcome_verified"


def _is_effective_capability_record(obj: dict[str, Any]) -> bool:
    """Return True only when a non-failed record is genuinely effective."""
    if _is_failed_capability_record(obj):
        return False
    if obj.get("effective") is False:
        return False
    if obj.get("effective") is True:
        return True
    return _is_verified_capability_record(obj)


def _make_check(
    check_id: str,
    name: str,
    status: str,
    detail: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "name": name,
        "status": status,
        "detail": detail,
        "evidence": evidence or {},
    }


def _iter_jsonl_objects(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read valid JSON object lines from a JSONL file. Returns (objects, invalid_count)."""
    objects: list[dict[str, Any]] = []
    invalid = 0
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return [], 1
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
        else:
            invalid += 1
    return objects, invalid


def _check_wheel_subpackage_parity(repo_root: Path) -> dict[str, Any]:
    pkg_root = repo_root / "fractalpus"
    if not pkg_root.is_dir():
        return _make_check(
            "wheel_subpackage_parity",
            "Wheel subpackage parity",
            "unobserved",
            "fractalpus/ directory not found",
            {"pkg_root": str(pkg_root)},
        )

    try:
        from setuptools import find_packages

        discovered_list = find_packages(
            where=str(repo_root), include=["fractalpus", "fractalpus.*"]
        )
    except ImportError:
        discovered_list = []
        for dirpath in pkg_root.rglob("*"):
            if not dirpath.is_dir() or "__pycache__" in dirpath.parts:
                continue
            if (dirpath / "__init__.py").is_file():
                rel = dirpath.relative_to(repo_root).parts
                if all(p.isidentifier() for p in rel):
                    discovered_list.append(".".join(rel))
        if (pkg_root / "__init__.py").is_file():
            discovered_list.append("fractalpus")
    discovered = set(discovered_list)
    py_dirs: set[str] = set()
    missing_init: list[str] = []
    not_discovered: list[str] = []

    for dir_path in sorted(pkg_root.rglob("*")):
        if not dir_path.is_dir():
            continue
        if "__pycache__" in dir_path.parts:
            continue
        has_py = any(p.is_file() and p.suffix == ".py" for p in dir_path.iterdir())
        if not has_py:
            continue
        rel = dir_path.relative_to(repo_root)
        dotted = ".".join(rel.parts)
        py_dirs.add(dotted)
        if not (dir_path / "__init__.py").is_file():
            missing_init.append(dotted)
        elif dotted not in discovered:
            not_discovered.append(dotted)

    if missing_init or not_discovered:
        parts = []
        if missing_init:
            parts.append(f"missing __init__.py: {', '.join(missing_init)}")
        if not_discovered:
            parts.append(f"not discovered: {', '.join(not_discovered)}")
        return _make_check(
            "wheel_subpackage_parity",
            "Wheel subpackage parity",
            "fail",
            "; ".join(parts),
            {
                "py_dirs_count": len(py_dirs),
                "discovered_count": len(discovered),
                "missing_init": missing_init,
                "not_discovered": not_discovered,
            },
        )

    return _make_check(
        "wheel_subpackage_parity",
        "Wheel subpackage parity",
        "pass",
        f"all {len(py_dirs)} .py-bearing subpackages discovered",
        {
            "py_dirs_count": len(py_dirs),
            "discovered_count": len(discovered),
            "missing_init": [],
            "not_discovered": [],
        },
    )


def _check_autopilot_liveness(repo_root: Path) -> dict[str, Any]:
    candidates = (
        repo_root / ".ops" / "autopilot_daemon.json",
        repo_root / ".ops" / "autopilot" / "autopilot_daemon.json",
    )
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return _make_check(
            "autopilot_liveness",
            "Autopilot liveness",
            "unobserved",
            "autopilot_daemon.json not found",
            {"checked": [str(p.relative_to(repo_root)) for p in candidates]},
        )

    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return _make_check(
            "autopilot_liveness",
            "Autopilot liveness",
            "fail",
            f"failed to parse {target.relative_to(repo_root)}: {exc}",
            {"path": str(target.relative_to(repo_root))},
        )

    tick_count = data.get("tick_count", 0) if isinstance(data, dict) else 0
    is_valid_int = isinstance(tick_count, (int, float)) and not isinstance(tick_count, bool)
    ticks = tick_count if is_valid_int else 0
    status = "pass" if ticks > 0 else "fail"
    return _make_check(
        "autopilot_liveness",
        "Autopilot liveness",
        status,
        f"tick_count={ticks}",
        {"path": str(target.relative_to(repo_root)), "tick_count": ticks},
    )


def _check_overlay_coverage(repo_root: Path) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    files: list[Path] = []
    for rel in (
        ".ops/routing_ledger.jsonl",
        ".ops/telemetry/routing_ledger.jsonl",
    ):
        p = repo_root / rel
        if p.is_file():
            files.append(p)
    sessions_dir = ops_dir / "sessions"
    if sessions_dir.is_dir():
        files.extend(sorted(p for p in sessions_dir.glob("*.jsonl") if p.is_file()))

    if not files:
        return _make_check(
            "overlay_coverage",
            "Overlay coverage",
            "unobserved",
            "no routing or session telemetry JSONL files found",
            {"files_checked": 0, "total_records": 0, "with_overlay_id": 0},
        )

    total = 0
    with_overlay = 0
    for fpath in files:
        objs, _ = _iter_jsonl_objects(fpath)
        for obj in objs:
            total += 1
            if _extract_overlay_id_from_record(obj):
                with_overlay += 1

    if total == 0:
        return _make_check(
            "overlay_coverage",
            "Overlay coverage",
            "fail",
            "telemetry files present but 0 records found",
            {
                "files_checked": len(files),
                "total_records": 0,
                "with_overlay_id": 0,
                "rate": 0.0,
            },
        )

    rate = with_overlay / total
    status = "pass" if rate > 0.0 else "fail"
    return _make_check(
        "overlay_coverage",
        "Overlay coverage",
        status,
        f"{with_overlay}/{total} records have overlay_id ({rate:.1%})",
        {
            "files_checked": len(files),
            "total_records": total,
            "with_overlay_id": with_overlay,
            "rate": round(rate, 6),
        },
    )


def _check_routing_ledger_samples(repo_root: Path) -> dict[str, Any]:
    candidates = (
        repo_root / ".ops" / "routing_ledger.jsonl",
        repo_root / ".ops" / "telemetry" / "routing_ledger.jsonl",
        repo_root / ".ops" / "autopilot" / "routing_ledger.jsonl",
    )
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return _make_check(
            "routing_ledger_samples",
            "Routing ledger samples",
            "unobserved",
            "routing_ledger.jsonl not found",
            {"checked": [str(p.relative_to(repo_root)) for p in candidates]},
        )

    objs, invalid = _iter_jsonl_objects(target)
    count = len(objs)
    status = "pass" if count > 0 else "fail"
    return _make_check(
        "routing_ledger_samples",
        "Routing ledger samples",
        status,
        f"routing_ledger_samples={count} (invalid_lines={invalid})",
        {
            "path": str(target.relative_to(repo_root)),
            "routing_ledger_samples": count,
            "invalid_lines": invalid,
        },
    )


def _check_pending_pre_invocation_notices_size(repo_root: Path) -> dict[str, Any]:
    matched: list[Path] = []
    for rel in (
        ".ops/pending_pre_invocation_notices.jsonl",
        ".ops/pending_pre_invocation_notices.json",
    ):
        p = repo_root / rel
        if p.is_file():
            matched.append(p)
    notices_dir = repo_root / ".ops" / "notices"
    if notices_dir.is_dir():
        matched.extend(
            sorted(
                p
                for p in notices_dir.glob("pending_pre_invocation_notices*")
                if p.is_file()
            )
        )

    if not matched:
        return _make_check(
            "pending_pre_invocation_notices_size",
            "Pending pre-invocation notices size",
            "unobserved",
            "no pending_pre_invocation_notices files found",
            {"files": [], "total_bytes": 0, "limit_bytes": _MAX_NOTICES_BYTES},
        )

    total_bytes = 0
    file_sizes: dict[str, int] = {}
    for p in matched:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        total_bytes += size
        file_sizes[str(p.relative_to(repo_root))] = size

    status = "fail" if total_bytes >= _MAX_NOTICES_BYTES else "pass"
    return _make_check(
        "pending_pre_invocation_notices_size",
        "Pending pre-invocation notices size",
        status,
        f"total_bytes={total_bytes} (limit={_MAX_NOTICES_BYTES})",
        {
            "files": file_sizes,
            "total_bytes": total_bytes,
            "limit_bytes": _MAX_NOTICES_BYTES,
        },
    )


def _check_zero_hidden_enable_dead_switches(repo_root: Path) -> dict[str, Any]:
    target = repo_root / "hooks" / "session_start.py"
    if not target.is_file():
        return _make_check(
            "zero_hidden_enable_dead_switches",
            "Zero hidden enable dead switches",
            "unobserved",
            "hooks/session_start.py not found",
            {"path": "hooks/session_start.py"},
        )

    try:
        text = target.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return _make_check(
            "zero_hidden_enable_dead_switches",
            "Zero hidden enable dead switches",
            "fail",
            f"failed to read hooks/session_start.py: {exc}",
            {"path": "hooks/session_start.py"},
        )

    hits: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _DEAD_SWITCH_RE.finditer(line):
            hits.append({"line": lineno, "symbol": match.group(0)})

    status = "fail" if hits else "pass"
    detail = (
        f"found {len(hits)} dead switch reference(s)"
        if hits
        else "no hidden FRACTALPUS_ENABLE_* dead switches found"
    )
    return _make_check(
        "zero_hidden_enable_dead_switches",
        "Zero hidden enable dead switches",
        status,
        detail,
        {"path": "hooks/session_start.py", "hits": hits},
    )


def _check_zero_unresolved_module_not_found(repo_root: Path) -> dict[str, Any]:
    candidates = (
        repo_root / ".ops" / "degraded_organs.jsonl",
        repo_root / ".ops" / "telemetry" / "degraded_organs.jsonl",
    )
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return _make_check(
            "zero_unresolved_module_not_found",
            "Zero unresolved ModuleNotFoundError",
            "unobserved",
            "degraded_organs.jsonl not found",
            {"checked": [str(p.relative_to(repo_root)) for p in candidates]},
        )

    objs, invalid = _iter_jsonl_objects(target)
    unresolved: list[dict[str, Any]] = []
    for obj in objs:
        if obj.get("resolved") is True or obj.get("status") == "resolved":
            continue
        if "ModuleNotFoundError" in json.dumps(obj):
            unresolved.append(obj)

    status = "fail" if unresolved else "pass"
    detail = (
        f"found {len(unresolved)} unresolved ModuleNotFoundError entry/entries"
        if unresolved
        else "no unresolved ModuleNotFoundError entries"
    )
    return _make_check(
        "zero_unresolved_module_not_found",
        "Zero unresolved ModuleNotFoundError",
        status,
        detail,
        {
            "path": str(target.relative_to(repo_root)),
            "unresolved_count": len(unresolved),
            "invalid_lines": invalid,
        },
    )


def _check_capability_ledger_verification(repo_root: Path) -> dict[str, Any]:
    candidates = (
        repo_root / ".ops" / "capability_ledger.jsonl",
        repo_root / ".ops" / "telemetry" / "capability_ledger.jsonl",
    )
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return _make_check(
            "capability_ledger_verification",
            "Capability ledger verification",
            "unobserved",
            "capability_ledger.jsonl not found",
            {"checked": [str(p.relative_to(repo_root)) for p in candidates]},
        )

    objs, invalid = _iter_jsonl_objects(target)
    verified = 0
    effective = 0
    failed_excluded = 0
    for obj in objs:
        if _is_failed_capability_record(obj):
            failed_excluded += 1
            continue
        if _is_verified_capability_record(obj):
            verified += 1
        if _is_effective_capability_record(obj):
            effective += 1

    evidence: dict[str, Any] = {
        "path": str(target.relative_to(repo_root)),
        "verified": verified,
        "effective": effective,
        "total": len(objs),
        "failed_excluded": failed_excluded,
        "invalid_lines": invalid,
    }
    for er_rel in (".ops/exec_receipts.jsonl", ".ops/smartscripts/exec_receipts.jsonl"):
        er_path = repo_root / er_rel
        if er_path.is_file():
            er_objs, _ = _iter_jsonl_objects(er_path)
            er_verified = sum(1 for o in er_objs if _is_verified_capability_record(o))
            er_effective = sum(1 for o in er_objs if _is_effective_capability_record(o))
            evidence["exec_receipts_path"] = er_rel
            evidence["exec_receipts_total"] = len(er_objs)
            evidence["exec_receipts_verified"] = er_verified
            evidence["exec_receipts_effective"] = er_effective
            break

    status = "pass" if verified > 0 else "fail"
    return _make_check(
        "capability_ledger_verification",
        "Capability ledger verification",
        status,
        f"verified={verified} effective={effective} / total={len(objs)}",
        evidence,
    )


def _check_smartscript_version_bloat(repo_root: Path) -> dict[str, Any]:
    ss_dir = repo_root / ".ops" / "smartscripts"
    if not ss_dir.is_dir():
        return _make_check(
            "smartscript_version_bloat",
            "SmartScript version bloat",
            "unobserved",
            ".ops/smartscripts/ directory not found",
            {"path": ".ops/smartscripts"},
        )

    versions_by_wf: dict[str, list[str]] = defaultdict(list)
    for entry in sorted(ss_dir.iterdir()):
        if entry.is_file():
            m = _VERSION_FILE_RE.match(entry.name)
            if m:
                versions_by_wf[m.group("name")].append(f"v{m.group('ver')}")
        elif entry.is_dir():
            for child in sorted(entry.iterdir()):
                if child.is_dir() and _VERSION_DIR_RE.match(child.name):
                    versions_by_wf[entry.name].append(child.name)

    bloated: dict[str, dict[str, Any]] = {}
    for wf, vers in sorted(versions_by_wf.items()):
        distinct = sorted(set(vers), key=lambda v: int(v[1:]))
        has_dups = len(vers) != len(distinct)
        if len(distinct) > 3 or has_dups:
            bloated[wf] = {
                "distinct_versions": distinct,
                "artifact_count": len(vers),
                "has_duplicates": has_dups,
            }

    status = "fail" if bloated else "pass"
    detail = (
        f"{len(bloated)} workflow(s) exceed version threshold or have duplicates"
        if bloated
        else f"checked {len(versions_by_wf)} versioned workflow(s), no bloat"
    )
    return _make_check(
        "smartscript_version_bloat",
        "SmartScript version bloat",
        status,
        detail,
        {
            "workflows_checked": len(versions_by_wf),
            "bloated": bloated,
        },
    )


def _check_zero_utf8_bom_json(repo_root: Path) -> dict[str, Any]:
    targets: list[Path] = []
    ops_dir = repo_root / ".ops"
    if ops_dir.is_dir():
        targets.extend(
            sorted(
                p
                for p in ops_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in {".json", ".jsonl"}
            )
        )
    for top_name in ("plugin.json", "fractalpus.config.json"):
        p = repo_root / top_name
        if p.is_file():
            targets.append(p)

    bom_hits: list[str] = []
    for p in targets:
        try:
            with p.open("rb") as fh:
                prefix = fh.read(len(_UTF8_BOM))
        except OSError:
            continue
        if prefix == _UTF8_BOM:
            bom_hits.append(str(p.relative_to(repo_root)))

    status = "fail" if bom_hits else "pass"
    detail = (
        f"found UTF-8 BOM in {len(bom_hits)} file(s)"
        if bom_hits
        else f"scanned {len(targets)} JSON/JSONL file(s), 0 BOM hits"
    )
    return _make_check(
        "zero_utf8_bom_json",
        "Zero UTF-8 BOM JSON",
        status,
        detail,
        {"files_scanned": len(targets), "bom_hits": bom_hits},
    )


def run_live_reality_census(
    repo_root: str | Path = ".",
    *,
    auto_recover: bool = False,
) -> dict[str, Any]:
    """Run all 10 Live Reality Census checks and return a structured report."""
    root = Path(repo_root).resolve()
    checks = [
        _check_wheel_subpackage_parity(root),
        _check_autopilot_liveness(root),
        _check_overlay_coverage(root),
        _check_routing_ledger_samples(root),
        _check_pending_pre_invocation_notices_size(root),
        _check_zero_hidden_enable_dead_switches(root),
        _check_zero_unresolved_module_not_found(root),
        _check_capability_ledger_verification(root),
        _check_smartscript_version_bloat(root),
        _check_zero_utf8_bom_json(root),
        check_hooks_native_shell_execution(root),
    ]
    passed = sum(1 for c in checks if c["status"] == "pass")
    failed = sum(1 for c in checks if c["status"] == "fail")
    warnings = sum(1 for c in checks if c["status"] in ("warn", "unobserved"))
    degraded_findings = extract_degraded_findings_from_census(checks)
    recovery_receipts = run_degraded_organ_recovery(
        degraded_findings,
        repo_root=root,
        auto_execute=auto_recover,
    )
    return {
        "checks": checks,
        "passed": passed,
        "failed": failed,
        "warnings": warnings,
        "overall_ok": failed == 0,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(root),
        "degraded_organ_recovery": summarize_recovery_receipts(recovery_receipts),
    }


def format_census_report(report: dict[str, Any]) -> str:
    """Render a human-readable summary of a census report dict."""
    overall = "PASS" if report["overall_ok"] else "FAIL"
    lines = [
        (
            f"Live Reality Census  overall={overall} "
            f"(passed={report['passed']} failed={report['failed']} warnings={report['warnings']})"
        ),
        f"  repo_root: {report['repo_root']}",
        f"  generated_at: {report['generated_at']}",
    ]
    for check in report["checks"]:
        tag = check["status"].upper().ljust(10)
        lines.append(f"  [{tag}] {check['id']}: {check['detail']}")
    recovery = report.get("degraded_organ_recovery")
    if isinstance(recovery, dict) and recovery.get("total", 0) > 0:
        lines.append(
            "  [RECOVERY  ] "
            f"total={recovery['total']} healed={recovery['healed']} escalated={recovery['escalated']}"
        )
    return "\n".join(lines)
