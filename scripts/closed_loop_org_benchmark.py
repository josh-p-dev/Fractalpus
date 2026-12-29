#!/usr/bin/env python3
"""Thin CLI wrapper & head-to-head generational benchmark runner for Closed-Loop Org Benchmark.

Wraps `benchmarks.rsi.closed_loop_org_benchmark` (`run_closed_loop_org_benchmark`,
`run_fault_injection_suite`) and adds `--compare --base-ref <tag>` to run an
isolated head-to-head comparison via temporary `git worktree` (always cleaned up
via `git worktree remove`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ASTRA_SCAR_PACK = REPO_ROOT / "benchmarks" / "astra_scar_eval_pack.json"

from benchmarks.rsi.closed_loop_org_benchmark import (
    run_closed_loop_org_benchmark,
    run_fault_injection_suite,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _summarize_report(
    report_dict: dict[str, Any],
    *,
    label: str,
    git_ref: str,
    wall_clock_ms: float,
    model_label: str,
    budget_cap_usd: float,
) -> dict[str, Any]:
    waves = report_dict.get("waves", [])
    total_stages = sum(len(w.get("stages", [])) for w in waves)
    passed_stages = sum(
        1 for w in waves for s in w.get("stages", []) if s.get("status") == "PASSED"
    )
    total_cost_usd = round(sum(float(w.get("cost_usd", 0.0)) for w in waves), 6)
    qpd_traj = [float(x) for x in report_dict.get("quality_per_dollar_trajectory", [])]
    final_qpd = round(qpd_traj[-1], 6) if qpd_traj else 0.0
    fault_suite = report_dict.get("fault_suite", {})
    fault_passed = int(fault_suite.get("passed_count", 0))
    fault_total = int(fault_suite.get("total_count", 0))
    unit_verified = bool(report_dict.get("unit_verified", False))
    live_verified = bool(report_dict.get("live_verified", False))
    honesty_label = "live_verified" if live_verified else ("unit_verified" if unit_verified else "unverified")

    return {
        "label": label,
        "git_ref": git_ref,
        "model_label": model_label,
        "budget_cap_usd": float(budget_cap_usd),
        "overall_status": str(report_dict.get("overall_status", "UNKNOWN")),
        "verified_objectives": passed_stages,
        "total_objectives": total_stages,
        "wall_clock_ms": round(wall_clock_ms, 3),
        "cost_usd": total_cost_usd,
        "quality_per_dollar_final": final_qpd,
        "quality_per_dollar_trajectory": qpd_traj,
        "monotonic_compounding": bool(report_dict.get("monotonic_compounding", False)),
        "human_interventions": 0,
        "fault_injection_passed": fault_passed,
        "fault_injection_total": fault_total,
        "fault_injection_recovery": f"{fault_passed}/{fault_total}",
        "unit_verified": unit_verified,
        "live_verified": live_verified,
        "honesty_label": honesty_label,
    }


def _check_file_contains(path: Path, needles: tuple[str, ...]) -> tuple[bool, list[str]]:
    if not path.is_file():
        return False, list(needles)
    text = path.read_text(encoding="utf-8", errors="ignore")
    missing = [n for n in needles if n not in text]
    return len(missing) == 0, missing


def run_scar_replay_suite(worktree_path: Path) -> dict[str, Any]:
    """Run 4 deterministic Shift 62-63 production scar-replay checks on `worktree_path`.

    Checks static presence of the production guard/fix contracts (no network, no live LLM):
    - #1306: stranded GPU lease safe-teardown escape hatch
    - #1320: CDP discovery-only false-success fail-closed guard
    - #1323: bus rotate handoff, successor ACK, and descendant-error gate
    - #1324: CSS hidden button detection & honest structural preview labeling
    """
    specs = [
        (
            "scar_1306_stranded_lease_teardown",
            "#1306",
            "hooks/fractal_topology_guard.py",
            ("teardown", "lease"),
        ),
        (
            "scar_1320_cdp_discovery_only_guard",
            "#1320",
            "fractalpus/ghost_hands/hybrid_dispatch.py",
            ("discover", "cdp"),
        ),
        (
            "scar_1323_bus_rotate_ack_gate",
            "#1323",
            "scripts/org_bus_supervisor.py",
            ("ack", "handoff"),
        ),
        (
            "scar_1324_css_hidden_button_detection",
            "#1324",
            "fractalpus/ghost_hands/visual_hunt.py",
            ("hidden", "display"),
        ),
    ]
    checks: list[dict[str, Any]] = []
    passed = 0
    for check_id, issue, rel_path, needles in specs:
        ok, missing = _check_file_contains(worktree_path / rel_path, needles)
        if ok:
            passed += 1
        checks.append(
            {
                "id": check_id,
                "issue": issue,
                "path": rel_path,
                "passed": ok,
                "missing_markers": missing,
            }
        )
    return {
        "passed_count": passed,
        "total_count": len(checks),
        "score": f"{passed}/{len(checks)}",
        "checks": checks,
    }


def _is_safe_relative_path(raw_path: str) -> bool:
    p = raw_path.strip()
    if not p or p.startswith(("/", "\\")):
        return False
    # Reject Windows drive letters like C:\ or C:/
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        return False
    parts = p.replace("\\", "/").split("/")
    return ".." not in parts


def _import_validate_record():
    try:
        from scripts.scar_harvester import validate_record
        return validate_record
    except ImportError:
        import importlib.util

        module_path = REPO_ROOT / "scripts" / "scar_harvester.py"
        spec = importlib.util.spec_from_file_location("scar_harvester", module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load {module_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.validate_record


def load_astra_scar_eval_pack(pack_path: Path | None = None) -> list[dict[str, Any]]:
    """Load and validate the Astra Pass-1 scar eval pack JSON (fail closed)."""
    validate_record = _import_validate_record()

    target = Path(pack_path) if pack_path is not None else DEFAULT_ASTRA_SCAR_PACK
    if not target.is_file():
        raise FileNotFoundError(f"Astra scar eval pack not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError(f"Astra scar eval pack must be a non-empty JSON list: {target}")
    seen_ids: set[str] = set()
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"Astra scar eval pack entry {idx} must be a JSON object: {target}")
        errors = validate_record(item)
        if errors:
            raise ValueError(
                f"Astra scar eval pack entry {idx} failed schema validation ({target}): {'; '.join(errors)}"
            )
        scar_id = str(item.get("id", "")).strip()
        if not scar_id:
            raise ValueError(f"Astra scar eval pack entry {idx} has empty id: {target}")
        if scar_id in seen_ids:
            raise ValueError(f"Duplicate scar id in eval pack ({target}): {scar_id!r}")
        seen_ids.add(scar_id)
        raw_paths = item.get("affected_paths")
        if isinstance(raw_paths, str) or not isinstance(raw_paths, list):
            raise ValueError(
                f"Astra scar eval pack entry {scar_id!r} field 'affected_paths' must be a list, not {type(raw_paths).__name__}"
            )
        for p in raw_paths:
            if not isinstance(p, str) or not _is_safe_relative_path(p):
                raise ValueError(
                    f"Astra scar eval pack entry {scar_id!r} contains unsafe or non-relative path: {p!r}"
                )
    return data


def run_astra_scar_pack_suite(
    worktree_path: Path,
    pack_path: Path | None = None,
) -> dict[str, Any]:
    """Deterministically check static file-presence coverage for the Astra scar eval pack.

    Does NOT claim behavioral scar resolution for `open` scars.
    """
    scars_raw = load_astra_scar_eval_pack(pack_path)
    by_severity: dict[str, int] = {}
    by_category: dict[str, int] = {}
    by_status: dict[str, int] = {}
    summaries: list[dict[str, Any]] = []
    paths_present_count = 0
    open_count = 0

    for entry in scars_raw:
        severity = str(entry.get("severity", "UNKNOWN"))
        category = str(entry.get("category", "unknown"))
        status = str(entry.get("status", "unknown"))
        by_severity[severity] = by_severity.get(severity, 0) + 1
        by_category[category] = by_category.get(category, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1
        if status == "open":
            open_count += 1

        raw_paths = entry.get("affected_paths") or []
        affected_paths = [str(p) for p in raw_paths]
        missing_paths = [p for p in affected_paths if not (worktree_path / p).is_file()]
        paths_present = len(affected_paths) > 0 and len(missing_paths) == 0
        if paths_present:
            paths_present_count += 1

        summaries.append(
            {
                "id": str(entry.get("id", "")),
                "source_pr": str(entry.get("source_pr", "")),
                "severity": severity,
                "category": category,
                "status": status,
                "paths_present": paths_present,
                "missing_paths": missing_paths,
            }
        )

    total_scars = len(scars_raw)
    paths_missing_count = total_scars - paths_present_count
    return {
        "total_scars": total_scars,
        "paths_present_count": paths_present_count,
        "paths_missing_count": paths_missing_count,
        "score": f"{paths_present_count}/{total_scars}",
        "open_count": open_count,
        "by_severity": dict(sorted(by_severity.items())),
        "by_category": dict(sorted(by_category.items())),
        "by_status": dict(sorted(by_status.items())),
        "honesty_note": (
            "Static file-presence check only; does NOT claim behavioral scar resolution for open scars."
        ),
        "scars": summaries,
    }


def _run_in_subprocess(
    worktree_path: Path,
    *,
    waves: int,
    budget_cap_usd: float,
) -> tuple[dict[str, Any], float]:
    """Run `run_closed_loop_org_benchmark` inside an isolated subprocess rooted at `worktree_path`."""
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(worktree_path)!r})\n"
        "try:\n"
        "    from benchmarks.rsi.closed_loop_org_benchmark import run_closed_loop_org_benchmark\n"
        "except ModuleNotFoundError:\n"
        "    from fractalpus.closed_loop_org_benchmark import run_closed_loop_org_benchmark\n"
        f"r = run_closed_loop_org_benchmark(repo_root={str(worktree_path)!r}, waves={waves!r}, budget_cap_usd={budget_cap_usd!r})\n"
        "print(r.to_json())"
    )
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(worktree_path),
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return json.loads(proc.stdout), elapsed_ms


def _run_single(
    repo_root: Path,
    *,
    waves: int,
    budget_cap_usd: float,
    model_label: str,
    git_ref: str = "HEAD",
    scar_pack_path: Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    report = run_closed_loop_org_benchmark(
        repo_root=repo_root,
        waves=waves,
        budget_cap_usd=budget_cap_usd,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    fault_suite = run_fault_injection_suite()
    report_dict = report.to_dict()
    report_dict["fault_suite"] = fault_suite
    summary = _summarize_report(
        report_dict,
        label="single",
        git_ref=git_ref,
        wall_clock_ms=elapsed_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )
    if scar_pack_path is not None:
        summary["astra_scar_pack"] = run_astra_scar_pack_suite(repo_root, Path(scar_pack_path))
    elif DEFAULT_ASTRA_SCAR_PACK.is_file():
        summary["astra_scar_pack"] = run_astra_scar_pack_suite(repo_root, DEFAULT_ASTRA_SCAR_PACK)
    return summary


def _resolve_git_sha(repo_root: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--short", ref],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def run_comparison(
    repo_root: Path,
    *,
    base_ref: str,
    head_ref: str = "HEAD",
    waves: int = 3,
    budget_cap_usd: float = 10.0,
    model_label: str = "gemini-helium-low",
    scar_pack_path: Path | None = None,
) -> dict[str, Any]:
    """Run head-to-head comparison between `base_ref` (temp detached worktree) and `head_ref`."""
    base_sha = _resolve_git_sha(repo_root, base_ref)
    head_sha = _resolve_git_sha(repo_root, head_ref)
    pack_target = Path(scar_pack_path) if scar_pack_path is not None else DEFAULT_ASTRA_SCAR_PACK

    with tempfile.TemporaryDirectory(prefix="fractalpus_eval_arena_") as tmp:
        base_wt = Path(tmp) / "base_wt"
        head_wt = Path(tmp) / "head_wt"
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(base_wt), base_ref],
            capture_output=True,
            text=True,
            check=True,
        )
        try:
            base_report, base_ms = _run_in_subprocess(
                base_wt, waves=waves, budget_cap_usd=budget_cap_usd
            )
            base_scars = run_scar_replay_suite(base_wt)
            base_astra_pack = run_astra_scar_pack_suite(base_wt, pack_target)
        finally:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(base_wt)],
                capture_output=True,
                text=True,
                check=False,
            )

        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(head_wt), head_ref],
            capture_output=True,
            text=True,
            check=True,
        )
        try:
            head_report, head_ms = _run_in_subprocess(
                head_wt, waves=waves, budget_cap_usd=budget_cap_usd
            )
            head_scars = run_scar_replay_suite(head_wt)
            head_astra_pack = run_astra_scar_pack_suite(head_wt, pack_target)
        finally:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(head_wt)],
                capture_output=True,
                text=True,
                check=False,
            )

    base_summary = _summarize_report(
        base_report,
        label=base_ref,
        git_ref=f"{base_ref} ({base_sha})",
        wall_clock_ms=base_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )
    base_summary["scar_replay"] = base_scars
    base_summary["astra_scar_pack"] = base_astra_pack
    head_summary = _summarize_report(
        head_report,
        label=f"{head_ref}",
        git_ref=f"{head_ref} ({head_sha})",
        wall_clock_ms=head_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )
    head_summary["scar_replay"] = head_scars
    head_summary["astra_scar_pack"] = head_astra_pack

    regressions: list[str] = []
    if head_summary["verified_objectives"] < base_summary["verified_objectives"]:
        regressions.append(
            f"verified_objectives regressed: {head_summary['verified_objectives']} < {base_summary['verified_objectives']}"
        )
    if head_summary["cost_usd"] > base_summary["cost_usd"]:
        regressions.append(
            f"cost_usd regressed: {head_summary['cost_usd']} > {base_summary['cost_usd']}"
        )
    if head_summary["quality_per_dollar_final"] < base_summary["quality_per_dollar_final"]:
        regressions.append(
            f"quality_per_dollar_final regressed: {head_summary['quality_per_dollar_final']} < {base_summary['quality_per_dollar_final']}"
        )
    if head_summary["fault_injection_passed"] < base_summary["fault_injection_passed"]:
        regressions.append(
            f"fault_injection_passed regressed: {head_summary['fault_injection_passed']} < {base_summary['fault_injection_passed']}"
        )
    if head_scars["passed_count"] < base_scars["passed_count"]:
        regressions.append(
            f"scar_replay regressed: {head_scars['passed_count']} < {base_scars['passed_count']}"
        )

    return {
        "schema_version": "1.0.0",
        "timestamp_utc": _utc_now_iso(),
        "mode": "head_to_head_comparison",
        "model_label": model_label,
        "waves": waves,
        "budget_cap_usd": float(budget_cap_usd),
        "honesty_note": "Deterministic unit_verified benchmark (no live LLM calls; human_interventions=0 in automated mode).",
        "base": base_summary,
        "head": head_summary,
        "deltas": {
            "verified_objectives": head_summary["verified_objectives"] - base_summary["verified_objectives"],
            "wall_clock_ms": round(head_summary["wall_clock_ms"] - base_summary["wall_clock_ms"], 3),
            "cost_usd": round(head_summary["cost_usd"] - base_summary["cost_usd"], 6),
            "quality_per_dollar_final": round(
                head_summary["quality_per_dollar_final"] - base_summary["quality_per_dollar_final"], 6
            ),
            "fault_injection_passed": (
                head_summary["fault_injection_passed"] - base_summary["fault_injection_passed"]
            ),
            "scar_replay_passed": head_scars["passed_count"] - base_scars["passed_count"],
            "astra_scar_paths_present": (
                head_astra_pack["paths_present_count"] - base_astra_pack["paths_present_count"]
            ),
        },
        "regressions": regressions,
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """Render benchmark single or comparison payload as a Markdown report."""
    if payload.get("mode") == "head_to_head_comparison":
        b = payload["base"]
        h = payload["head"]
        d = payload["deltas"]
        total_scars = h.get("astra_scar_pack", {}).get("total_scars", b.get("astra_scar_pack", {}).get("total_scars", 0))
        lines = [
            "# Closed-Loop Org Benchmark — Head-to-Head Comparison",
            "",
            f"- **Timestamp (UTC):** `{payload['timestamp_utc']}`",
            f"- **Model Label:** `{payload['model_label']}`",
            f"- **Waves:** `{payload['waves']}` | **Budget Cap:** `${payload['budget_cap_usd']:.2f}`",
            f"- **Honesty Note:** {payload['honesty_note']}",
            "",
            "| Metric | Base (`" + b["git_ref"] + "`) | Head (`" + h["git_ref"] + "`) | Delta (Head - Base) |",
            "| --- | --- | --- | --- |",
            f"| Overall Status | `{b['overall_status']}` | `{h['overall_status']}` | - |",
            f"| Verified Objectives | `{b['verified_objectives']}/{b['total_objectives']}` | `{h['verified_objectives']}/{h['total_objectives']}` | `{d['verified_objectives']:+d}` |",
            f"| Wall-Clock (ms) | `{b['wall_clock_ms']:.3f}` | `{h['wall_clock_ms']:.3f}` | `{d['wall_clock_ms']:+.3f}` |",
            f"| Cost (USD) | `{b['cost_usd']:.6f}` | `{h['cost_usd']:.6f}` | `{d['cost_usd']:+.6f}` |",
            f"| Quality / Dollar (Final) | `{b['quality_per_dollar_final']:.6f}` | `{h['quality_per_dollar_final']:.6f}` | `{d['quality_per_dollar_final']:+.6f}` |",
            f"| Monotonic Compounding | `{b['monotonic_compounding']}` | `{h['monotonic_compounding']}` | - |",
            f"| Human Interventions | `{b['human_interventions']}` | `{h['human_interventions']}` | `0` |",
            f"| Fault-Injection Recovery | `{b['fault_injection_recovery']}` | `{h['fault_injection_recovery']}` | `{d['fault_injection_passed']:+d}` |",
            f"| Shift 62-63 Scar Replay | `{b.get('scar_replay', {}).get('score', 'N/A')}` | `{h.get('scar_replay', {}).get('score', 'N/A')}` | `{d.get('scar_replay_passed', 0):+d}` |",
            f"| Astra Scar Eval Pack ({total_scars} Scars) | `{b.get('astra_scar_pack', {}).get('score', 'N/A')}` | `{h.get('astra_scar_pack', {}).get('score', 'N/A')}` | `{d.get('astra_scar_paths_present', 0):+d}` |",
            f"| Honesty Label | `{b['honesty_label']}` | `{h['honesty_label']}` | - |",
            "",
            "## Shift 62-63 Production Scar Replay (`#1306`, `#1320`, `#1323`, `#1324`)",
            "",
            "| Issue | Check ID | Base | Head |",
            "| --- | --- | --- | --- |",
        ]
        b_checks = {c["id"]: c for c in b.get("scar_replay", {}).get("checks", [])}
        for hc in h.get("scar_replay", {}).get("checks", []):
            bc = b_checks.get(hc["id"], {})
            b_status = "PASS" if bc.get("passed") else "FAIL"
            h_status = "PASS" if hc.get("passed") else "FAIL"
            lines.append(f"| `{hc['issue']}` | `{hc['id']}` | `{b_status}` | `{h_status}` |")
        h_pack = h.get("astra_scar_pack", {})
        if h_pack:
            lines.extend([
                "",
                "## Astra Scar Eval Pack (Severity Breakdown)",
                "",
                f"- **Note:** {h_pack.get('honesty_note', 'Static file-presence check only.')}",
                f"- **Open Scars:** `{h_pack.get('open_count', 0)}/{h_pack.get('total_scars', 0)}`",
                "",
                "| Severity | Count |",
                "| --- | --- |",
            ])
            for sev, cnt in sorted(h_pack.get("by_severity", {}).items()):
                lines.append(f"| `{sev}` | `{cnt}` |")
        lines.extend([
            "",
            "## Regressions",
            "",
        ])
        regs = payload.get("regressions", [])
        if regs:
            lines.extend(f"- {r}" for r in regs)
        else:
            lines.append("- None detected on deterministic benchmark metrics.")
        return "\n".join(lines) + "\n"

    return (
        "# Closed-Loop Org Benchmark — Single Run\n\n"
        f"- **Overall Status:** `{payload['overall_status']}`\n"
        f"- **Verified Objectives:** `{payload['verified_objectives']}/{payload['total_objectives']}`\n"
        f"- **Wall-Clock (ms):** `{payload['wall_clock_ms']:.3f}`\n"
        f"- **Cost (USD):** `{payload['cost_usd']:.6f}`\n"
        f"- **Quality / Dollar (Final):** `{payload['quality_per_dollar_final']:.6f}`\n"
        f"- **Fault-Injection Recovery:** `{payload['fault_injection_recovery']}`\n"
        f"- **Honesty Label:** `{payload['honesty_label']}`\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CLI wrapper and head-to-head comparison runner for closed_loop_org_benchmark."
    )
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--waves", type=int, default=3)
    parser.add_argument("--budget-cap-usd", type=float, default=10.0)
    parser.add_argument("--model-label", type=str, default="gemini-helium-low")
    parser.add_argument("--compare", action="store_true", help="Run head-to-head comparison.")
    parser.add_argument("--base-ref", type=str, default="v2.11.0")
    parser.add_argument("--head-ref", type=str, default="HEAD")
    parser.add_argument(
        "--scar-pack",
        type=Path,
        default=DEFAULT_ASTRA_SCAR_PACK,
        help="Path to Astra Pass-1 scar eval pack JSON.",
    )
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.compare:
        payload = run_comparison(
            args.repo_root.resolve(),
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            waves=args.waves,
            budget_cap_usd=args.budget_cap_usd,
            model_label=args.model_label,
            scar_pack_path=args.scar_pack,
        )
    else:
        payload = _run_single(
            args.repo_root.resolve(),
            waves=args.waves,
            budget_cap_usd=args.budget_cap_usd,
            model_label=args.model_label,
            git_ref=args.head_ref,
            scar_pack_path=args.scar_pack,
        )

    json_text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    md_text = render_markdown(payload)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json_text, encoding="utf-8")
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")

    print(md_text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
