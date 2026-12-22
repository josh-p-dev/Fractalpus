#!/usr/bin/env python3
"""Thin CLI wrapper & head-to-head generational benchmark runner for Closed-Loop Org Benchmark.

Wraps `fractalpus.closed_loop_org_benchmark` (`run_closed_loop_org_benchmark`,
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.closed_loop_org_benchmark import (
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
            "fractalpus/cul/hybrid_dispatch.py",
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
            "fractalpus/cul/visual_hunt.py",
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


def _run_in_subprocess(
    worktree_path: Path,
    *,
    waves: int,
    budget_cap_usd: float,
) -> tuple[dict[str, Any], float]:
    """Run `run_closed_loop_org_benchmark` inside an isolated subprocess rooted at `worktree_path`."""
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(worktree_path)!r}); "
        "from fractalpus.closed_loop_org_benchmark import run_closed_loop_org_benchmark; "
        f"r = run_closed_loop_org_benchmark(repo_root={str(worktree_path)!r}, waves={waves!r}, budget_cap_usd={budget_cap_usd!r}); "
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
    return _summarize_report(
        report_dict,
        label="single",
        git_ref=git_ref,
        wall_clock_ms=elapsed_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )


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
) -> dict[str, Any]:
    """Run head-to-head comparison between `base_ref` (temp detached worktree) and `head_ref`."""
    base_sha = _resolve_git_sha(repo_root, base_ref)
    head_sha = _resolve_git_sha(repo_root, head_ref)

    with tempfile.TemporaryDirectory(prefix="fractalpus_eval_arena_") as tmp:
        wt_path = Path(tmp) / "base_wt"
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt_path), base_ref],
            capture_output=True,
            text=True,
            check=True,
        )
        try:
            base_report, base_ms = _run_in_subprocess(
                wt_path, waves=waves, budget_cap_usd=budget_cap_usd
            )
            base_scars = run_scar_replay_suite(wt_path)
        finally:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_path)],
                capture_output=True,
                text=True,
                check=False,
            )

    head_report, head_ms = _run_in_subprocess(
        repo_root, waves=waves, budget_cap_usd=budget_cap_usd
    )
    head_scars = run_scar_replay_suite(repo_root)

    base_summary = _summarize_report(
        base_report,
        label=base_ref,
        git_ref=f"{base_ref} ({base_sha})",
        wall_clock_ms=base_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )
    base_summary["scar_replay"] = base_scars
    head_summary = _summarize_report(
        head_report,
        label=f"{head_ref}",
        git_ref=f"{head_ref} ({head_sha})",
        wall_clock_ms=head_ms,
        model_label=model_label,
        budget_cap_usd=budget_cap_usd,
    )
    head_summary["scar_replay"] = head_scars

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
        },
        "regressions": regressions,
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """Render benchmark single or comparison payload as a Markdown report."""
    if payload.get("mode") == "head_to_head_comparison":
        b = payload["base"]
        h = payload["head"]
        d = payload["deltas"]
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
        )
    else:
        payload = _run_single(
            args.repo_root.resolve(),
            waves=args.waves,
            budget_cap_usd=args.budget_cap_usd,
            model_label=args.model_label,
            git_ref=args.head_ref,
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
