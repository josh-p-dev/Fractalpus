"""Wave plan builder, Markdown executive brief renderer, self-test, and CLI entry point.

Pure Python 3.10+ standard library, zero external dependencies.
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from ._common import (
    DETECTOR_CATEGORIES,
    IMMUTABLE_RAIL_EXIT_CODE,
    MAST_CODES,
    MAX_SCAR_LINE_CHARS,
    ImmutableRailViolation,
    _ANTI_SERIAL_CATEGORY,
    _ANTI_SERIAL_MAST_CODE,
    _CATEGORY_META,
    _IMMUTABLE_RAIL_IMPORT_ERROR,
    _atomic_write_text,
    _facade_attr,
    _is_int,
    _short_text,
    _slugify,
    _stable_hash8,
    _utc_now_iso,
    assert_mutation_allowed,
    load_sibling_module,
)
from .borax_tournament import run_borax_tournament
from .ops_miner import harvest_friction_runs, mine_ops_dir
from .pathology_detector import _finding_rank_key, classify_findings
from .scar_triage import (
    _scar_json_line,
    build_scars,
    enforce_disjoint_plan,
    find_glob_overlaps,
)


def build_wave_plan(
    findings: list[dict[str, Any]],
    *,
    repo: str = "",
    source_ops_dir: str = "",
    min_frequency: int = 1,
    generated_utc: str | None = None,
) -> dict[str, Any]:
    """Synthesize a gh_board-compatible disjoint next-wave plan from classified findings."""
    now_iso = generated_utc or _utc_now_iso()
    by_cat: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for f in findings:
        by_cat[str(f.get("category") or "STALL_OR_REPEATED_ERROR")].append(f)

    epics: list[dict[str, Any]] = []
    for cat in (_ANTI_SERIAL_CATEGORY, *DETECTOR_CATEGORIES):
        cat_findings = sorted(by_cat.get(cat) or [], key=_finding_rank_key)
        if not cat_findings:
            continue
        meta = _CATEGORY_META[cat]
        cat_slug = _slugify(cat, 24)
        ep_key = f"rsi-epic-{cat_slug}"
        total_freq = sum(int(f.get("frequency") or 1) for f in cat_findings)
        total_wall_wasted = round(sum(float(f.get("wall_sec_wasted") or 0.0) for f in cat_findings), 3)
        ep_prio = "P0" if any(f.get("severity") == "P0" for f in cat_findings) else str(meta["priority"])

        pool = list(meta["sub_glob_pool"])
        sub_issues: list[dict[str, Any]] = []
        for idx, f in enumerate(cat_findings):
            sig = str(f.get("signature") or f"{cat}-{idx}")
            mc = str(f.get("mast_code") or "FM-1.1")
            prio = str(f.get("severity") or ep_prio)
            if prio not in ("P0", "P1", "P2"):
                prio = "P1"
            f_wasted = round(float(f.get("wall_sec_wasted") or 0.0), 3)
            sub_key = f"rsi-{cat_slug}-{_slugify(sig, 20)}-{_stable_hash8(sig)}"
            sub_glob = pool[idx] if idx < len(pool) else f"docs/rsi_tasks/{_slugify(sub_key, 36)}.md"
            receipts = list(f.get("receipts") or [])
            receipt_lines = "\n".join(f"- `{r}`" for r in receipts[:3]) or "- *(none)*"
            body = (
                f"## RSI Finding (`{mc}` — {MAST_CODES.get(mc, '')})\n\n"
                f"- **Category:** `{cat}`\n"
                f"- **Signature:** `{sig}`\n"
                f"- **Frequency:** `{int(f.get('frequency') or 1)}`\n"
                f"- **Wall Sec Wasted:** `{f_wasted}`\n"
                f"- **Owned Globs:** `{sub_glob}`\n\n"
                f"### Evidence Receipts\n{receipt_lines}\n\n"
                f"### Proposed Remediation\n{meta['remediation']}\n"
            )
            sub_issues.append({
                "key": sub_key,
                "title": f"[{mc}] {_short_text(str(f.get('title') or sig), 84)}",
                "priority": prio,
                "labels": ["type:bug", f"priority:{prio}", "level:L2"],
                "status": "ready",
                "owned_globs": [sub_glob],
                "mast_code": mc,
                "category": cat,
                "frequency": int(f.get("frequency") or 1),
                "wall_sec_wasted": f_wasted,
                "body": body,
            })

        ep_body = (
            f"## RSI Next-Wave Epic — `{cat}`\n\n"
            f"- **Total Occurrences:** `{total_freq}` across `{len(sub_issues)}` finding(s)\n"
            f"- **Wall Sec Wasted:** `{total_wall_wasted}`\n"
            f"- **Primary Remediation:** {meta['remediation']}\n"
            f"- **Generated UTC:** `{now_iso}`\n"
        )
        epics.append({
            "key": ep_key,
            "title": f"[RSI] {meta['title']} ({total_freq}x)",
            "priority": ep_prio,
            "labels": ["type:epic", f"priority:{ep_prio}", "level:L1"],
            "status": "ready",
            "owned_globs": list(meta["epic_globs"]),
            "wall_sec_wasted": total_wall_wasted,
            "body": ep_body,
            "sub_issues": sub_issues,
        })

    plan: dict[str, Any] = {
        "schema_version": "1.0",
        "repo": repo,
        "generated_utc": now_iso,
        "source_ops_dir": source_ops_dir,
        "min_frequency": max(1, int(min_frequency)),
        "disjointness_verified": False,
        "epics": epics,
        "standalone_issues": [],
    }
    return enforce_disjoint_plan(plan)


def render_markdown_brief(report: dict[str, Any]) -> str:
    """Render a high-SNR Markdown executive RSI brief."""
    summary = report.get("summary") or {}
    stats = report.get("artifact_stats") or {}
    mast = report.get("mast_breakdown") or {}
    findings = report.get("findings") or []
    scars = report.get("scars") or []
    plan = report.get("plan") or {}
    disjoint = report.get("disjointness") or {}
    epics = plan.get("epics") or []

    lines: list[str] = [
        "# Post-Wave RSI Proposal Brief",
        "",
        f"- **Generated UTC:** `{summary.get('generated_utc', '')}`",
        f"- **Min Frequency Filter:** `{summary.get('min_frequency', 1)}`",
        f"- **Raw Events / Findings:** `{summary.get('total_raw_events', 0)}` events / `{summary.get('total_raw_findings', 0)}` distinct",
        f"- **Filtered Findings:** `{summary.get('total_filtered_findings', 0)}`",
        f"- **Disjointness Verified:** `{disjoint.get('verified', False)}` (`epic_overlaps={disjoint.get('epic_overlaps', 0)}`, `sub_issue_overlaps={disjoint.get('sub_issue_overlaps', 0)}`)",
        "",
        "## Mined Artifact Counts",
        "",
        "| Artifact Type | Count |",
        "| --- | ---: |",
        f"| `DONE.json` | {stats.get('done_files', 0)} |",
        f"| `pcp_card.json` | {stats.get('pcp_cards', 0)} |",
        f"| Transcript JSONL | {stats.get('transcript_files', 0)} |",
        f"| Graveyard JSONL (entries) | {stats.get('graveyard_files', 0)} ({stats.get('graveyard_entries', 0)}) |",
        f"| `manifest_telemetry_*.json` | {stats.get('manifest_telemetry_files', 0)} |",
        f"| Registry / Manifest JSON | {stats.get('registry_or_manifest_files', 0)} |",
        f"| `SHIFT_HANDOFF.json` | {stats.get('shift_handoff_files', 0)} |",
        f"| Hook Telemetry Files | {stats.get('hook_telemetry_files', 0)} |",
        f"| Malformed / Partial Files | {stats.get('malformed_files', 0)} |",
        "",
        "## MAST Failure Breakdown (`FM-1.1`..`FM-3.3`)",
        "",
        "| MAST Code | Description | Count |",
        "| --- | --- | ---: |",
    ]
    for code, desc in MAST_CODES.items():
        lines.append(f"| `{code}` | {desc} | {mast.get(code, 0)} |")

    lines.extend(["", "## Top Recurring Friction Items", ""])
    if not findings:
        lines.append("- *(none above min_frequency threshold)*")
    else:
        for f in findings[:15]:
            rec = (f.get("receipts") or [""])[0]
            wasted = round(float(f.get("wall_sec_wasted") or 0.0), 3)
            wasted_tag = f", wall_sec_wasted={wasted}s" if wasted > 0.0 or f.get("mast_code") == _ANTI_SERIAL_MAST_CODE else ""
            lines.append(
                f"- **[{f.get('severity', 'P1')}] `{f.get('mast_code')}` / `{f.get('category')}` ({f.get('frequency')}x{wasted_tag}):** "
                f"{f.get('title')} — receipt: `{rec}`"
            )

    lines.extend(["", f"## Candidate Bi-Temporal Graveyard Scars (`{len(scars)}`)", ""])
    if not scars:
        lines.append("- *(none)*")
    else:
        for s in scars[:15]:
            lines.append(
                f"- `{s.get('id')}` (`{s.get('mast_code')}`, `{s.get('frequency')}x`, verified=`{s.get('receipt_verified')}`): "
                f"{s.get('title')} -> `{s.get('remediation')}`"
            )

    lines.extend(["", f"## Proposed Disjoint Next-Wave Plan (`{len(epics)}` Epics)", ""])
    if not epics:
        lines.append("- *(no epics proposed)*")
    else:
        for ep in epics:
            globs = ", ".join(f"`{g}`" for g in (ep.get("owned_globs") or []))
            lines.append(f"### {ep.get('title')} (`{ep.get('priority')}` · {globs})")
            for sub in ep.get("sub_issues") or []:
                s_globs = ", ".join(f"`{g}`" for g in (sub.get("owned_globs") or []))
                lines.append(f"- `{sub.get('key')}` (`{sub.get('priority')}`, {s_globs}): {sub.get('title')}")
            lines.append("")

    bt = report.get("borax_tournament")
    if isinstance(bt, dict):
        lines.extend([
            "## Borax Hunt & Challenger Tournament",
            "",
            f"- **Mode:** `{bt.get('mode')}` | **Model:** `{bt.get('model')}` | **Effort:** `{bt.get('effort')}` | **k:** `{bt.get('k')}`",
            f"- **Base SHA:** `{bt.get('base_sha')}`",
            f"- **Verdict:** `{bt.get('verdict')}` | **Winner:** `{bt.get('winner_id')}` | **Leaked Worktrees:** `{bt.get('leaked_worktrees', 0)}` | **Leaked Refs:** `{bt.get('leaked_refs', 0)}`",
            "",
            "| Candidate | Challenger Exit | Oracle Exit | Diff Lines | Elapsed (s) | Eligible | Error |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
        ])
        for cand in bt.get("candidates") or []:
            lines.append(
                f"| `{cand.get('id')}` | {cand.get('challenger_exit')} | {cand.get('oracle_exit')} | "
                f"{cand.get('diff_lines')} | {cand.get('elapsed_s')} | `{cand.get('eligible')}` | `{cand.get('error') or ''}` |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def generate_report(
    ops_dir: Path | str,
    *,
    min_frequency: int = 1,
    repo: str = "",
) -> dict[str, Any]:
    """Run full deterministic mining -> classification -> scars -> disjoint plan pipeline."""
    now_iso = _utc_now_iso()
    _mine_ops_dir = _facade_attr("mine_ops_dir", mine_ops_dir)
    _classify_findings = _facade_attr("classify_findings", classify_findings)
    _build_scars = _facade_attr("build_scars", build_scars)
    _build_wave_plan = _facade_attr("build_wave_plan", build_wave_plan)

    mined = _mine_ops_dir(ops_dir)
    classified = _classify_findings(mined, min_frequency=min_frequency)
    scars = _build_scars(classified["findings"], generated_utc=now_iso)
    ops_label = Path(ops_dir).name or "ops"
    plan = _build_wave_plan(
        classified["findings"],
        repo=repo,
        source_ops_dir=ops_label,
        min_frequency=min_frequency,
        generated_utc=now_iso,
    )
    epic_overlaps = find_glob_overlaps(
        [(str(ep.get("key")), list(ep.get("owned_globs") or [])) for ep in plan["epics"]]
    )
    sub_overlaps = find_glob_overlaps(
        [
            (str(sub.get("key")), list(sub.get("owned_globs") or []))
            for ep in plan["epics"]
            for sub in (ep.get("sub_issues") or [])
        ]
    )

    return {
        "summary": {
            "generated_utc": now_iso,
            "min_frequency": classified["min_frequency"],
            "total_raw_events": classified["total_raw_events"],
            "total_raw_findings": classified["total_raw_findings"],
            "total_filtered_findings": classified["total_filtered_findings"],
            "scar_count": len(scars),
            "epic_count": len(plan["epics"]),
            "sub_issue_count": sum(len(ep.get("sub_issues") or []) for ep in plan["epics"]),
            "malformed_files": mined["artifact_stats"]["malformed_files"],
        },
        "artifact_stats": mined["artifact_stats"],
        "mast_breakdown": classified["mast_breakdown"],
        "raw_mast_breakdown": classified["raw_mast_breakdown"],
        "category_breakdown": classified["category_breakdown"],
        "raw_category_breakdown": classified["raw_category_breakdown"],
        "findings": classified["findings"],
        "scars": scars,
        "plan": plan,
        "disjointness": {
            "verified": not epic_overlaps and not sub_overlaps,
            "epic_overlaps": len(epic_overlaps),
            "sub_issue_overlaps": len(sub_overlaps),
        },
        "warnings": mined["warnings"],
    }


def _import_gh_board() -> Any:
    return load_sibling_module("gh_board")


def run_self_test() -> dict[str, Any]:
    """Run standalone synthetic self-test covering mining, scars, disjointness, and gh_board."""
    _generate_report = _facade_attr("generate_report", generate_report)
    _import_gh_board_fn = _facade_attr("_import_gh_board", _import_gh_board)
    _render_markdown_brief = _facade_attr("render_markdown_brief", render_markdown_brief)

    with tempfile.TemporaryDirectory(prefix="rsi_propose_selftest_") as tmp:
        root = Path(tmp)
        (root / "wave1" / "slot_ok").mkdir(parents=True)
        (root / "wave1" / "slot_bad").mkdir(parents=True)
        (root / ".ops").mkdir(parents=True)

        # Valid DONE.json
        (root / "wave1" / "slot_ok" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_ok",
                "status": "completed",
                "conversation_id": "cid-ok-1",
                "deliverable_path": "wave1/slot_ok/deliverable.md",
                "completed_utc": "2026-01-01T00:00:00Z",
                "gh_issue_updated": True,
                "pcp_level": "L2",
                "pcp_role": "builder",
                "model": "test-model",
            }),
            encoding="utf-8",
        )
        # Invalid DONE.json (missing keys, bad status, gh_issue_updated=false)
        (root / "wave1" / "slot_bad" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_bad",
                "status": "mystery_state",
                "gh_issue_updated": False,
            }),
            encoding="utf-8",
        )
        # Malformed DONE.json
        (root / "wave1" / "DONE.json").write_text("{broken json", encoding="utf-8")

        # PCP card missing metadata
        (root / "wave1" / "slot_bad" / "pcp_card.json").write_text(
            json.dumps({"conversation_id": "cid-bad-1"}),
            encoding="utf-8",
        )
        # Registry with missing conversation_id & model
        (root / "wave1" / "l2_registry.json").write_text(
            json.dumps({"conversations": [{"slot": "orphan_slot"}]}),
            encoding="utf-8",
        )
        # Telemetry with L1 and L0 step blowups
        (root / "wave1" / "manifest_telemetry_demo.json").write_text(
            json.dumps({
                "conversations": [
                    {"conversation_id": "cid-l1", "pcp_level": "L1", "steps": 45},
                    {"conversation_id": "cid-l0", "pcp_level": "L0", "steps": 185},
                ]
            }),
            encoding="utf-8",
        )
        # SHIFT_HANDOFF.json
        (root / "wave1" / "SHIFT_HANDOFF.json").write_text(
            json.dumps({
                "conversation_id": "cid-l0",
                "role_level": "L0",
                "trigger_reasons": ["steps=170 >= 160"],
            }),
            encoding="utf-8",
        )
        # Hook telemetry with block/false_positive
        (root / "wave1" / "hook_telemetry.json").write_text(
            json.dumps({
                "events": [
                    {"hook": "impulse_gate", "decision": "block", "false_positive": True},
                ]
            }),
            encoding="utf-8",
        )
        # Transcript with repeated error, stall, and malformed line
        (root / "wave1" / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"content": "Error: connection refused while fetching fixture"}),
                json.dumps({"content": "Error: connection refused while fetching fixture"}),
                json.dumps({"content": "Task stalled and timed out waiting for lock"}),
                "{partial json line",
            ])
            + "\n",
            encoding="utf-8",
        )
        # Existing graveyard scar
        (root / ".ops" / "graveyard.jsonl").write_text(
            json.dumps({"id": "scar-prev", "title": "Prior FM-3.2", "mast_code": "FM-3.2"}) + "\n",
            encoding="utf-8",
        )

        # Full run (min_frequency=1)
        report1 = _generate_report(root, min_frequency=1, repo="acme/demo")
        cats1 = {f["category"] for f in report1["findings"]}
        missing_cats = set(DETECTOR_CATEGORIES) - cats1
        assert not missing_cats, f"Missing detector categories in self-test: {missing_cats}"
        assert report1["artifact_stats"]["malformed_files"] >= 2, "Expected malformed file tracking"
        assert report1["disjointness"]["verified"] is True, "Plan must be disjoint"

        # Verify scar bounds (< 800 chars)
        assert report1["scars"], "Expected candidate scars"
        for s in report1["scars"]:
            line = _scar_json_line(s)
            assert len(line) < MAX_SCAR_LINE_CHARS, f"Scar line too long ({len(line)})"
            assert s["valid_to"] is None
            assert s["mast_code"] in MAST_CODES

        # Verify min_frequency filtering drops singletons
        report2 = _generate_report(root, min_frequency=2, repo="acme/demo")
        assert report2["summary"]["total_filtered_findings"] < report1["summary"]["total_filtered_findings"]
        assert all(f["frequency"] >= 2 for f in report2["findings"])

        # Negative test for glob overlap detector + enforce_disjoint_plan repair
        overlaps = find_glob_overlaps([("a", ["scripts/*.py"]), ("b", ["scripts/rsi_*.py"])])
        assert overlaps, "Expected glob overlap detector to catch scripts/*.py vs scripts/rsi_*.py"
        dirty_plan = {
            "epics": [
                {"key": "e1", "owned_globs": ["scripts/"], "sub_issues": [
                    {"key": "s1", "owned_globs": ["scripts/a.py"]},
                    {"key": "s2", "owned_globs": ["scripts/*.py"]},
                ]},
                {"key": "e2", "owned_globs": ["scripts/foo.py"], "sub_issues": []},
            ]
        }
        repaired = enforce_disjoint_plan(dirty_plan)
        assert repaired["disjointness_verified"] is True

        # Verify gh_board.py compatibility
        gh_board = _import_gh_board_fn()
        errs = gh_board.validate_wave_plan(report1["plan"])
        assert not errs, f"gh_board.validate_wave_plan failed: {errs}"
        dry = gh_board.apply_wave_plan(report1["plan"], repo="acme/demo", dry_run=True)
        assert dry["dry_run"] is True and dry["repo"] == "acme/demo"

        # Verify markdown brief renders cleanly
        md = _render_markdown_brief(report1)
        assert "MAST Failure Breakdown" in md and "Proposed Disjoint Next-Wave Plan" in md

        return {
            "self_test": "PASS",
            "categories_detected": sorted(cats1),
            "raw_events": report1["summary"]["total_raw_events"],
            "filtered_min1": report1["summary"]["total_filtered_findings"],
            "filtered_min2": report2["summary"]["total_filtered_findings"],
            "scar_count": len(report1["scars"]),
            "max_scar_line_len": max(len(_scar_json_line(s)) for s in report1["scars"]),
            "epic_count": len(report1["plan"]["epics"]),
            "gh_board_dry_run": True,
        }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Deterministic post-wave RSI forensics miner and disjoint wave-plan proposer.",
    )
    p.add_argument("--ops-dir", default="", help="Path to ops directory to mine recursively.")
    p.add_argument("--out-plan", default="", help="Optional output path for next_wave_plan.json.")
    p.add_argument("--out-md", default="", help="Optional output path for Markdown executive brief.")
    p.add_argument("--out-scars", default="", help="Optional output path for candidate scars JSONL.")
    p.add_argument("--min-frequency", type=int, default=1, help="Minimum finding frequency (default: 1).")
    p.add_argument("--repo", default="", help="Target owner/repo for generated wave plan.")
    p.add_argument("--json", action="store_true", help="Print full structured JSON report to stdout.")
    p.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p.add_argument("--self-test", action="store_true", help="Run standalone synthetic self-test and exit 0.")
    p.add_argument(
        "--astra-borax-hunt",
        action="store_true",
        help="Enable cross-harness counterexample/mutant hunt and challenger tournament.",
    )
    p.add_argument(
        "--mode",
        choices=("report", "challenger"),
        default="report",
        help="Execution mode ('challenger' implies --astra-borax-hunt).",
    )
    p.add_argument("--challenger-k", type=int, default=2, help="Number of challenger worktree candidates (default: 2).")
    p.add_argument("--oracle-cmd", default="", help="Executable oracle command run inside each candidate worktree.")
    p.add_argument("--challenger-cmd", default="", help="Optional challenger command override for offline/CI stubs.")
    p.add_argument("--worktree-root", default="", help="Optional directory root for disposable challenger worktrees.")
    p.add_argument("--timeout", type=float, default=300.0, help="Per-command timeout in seconds (default: 300.0).")
    p.add_argument("--repo-root", default="", help="Optional git repository root for worktrees and script resolution.")
    p.add_argument("--run-guards", action="store_true", help="Run compiled pre-push code guards and exit 0/1.")
    p.add_argument("--run-wave-guards", action="store_true", help="Run compiled anti-serial pre-closeout wave guards and exit 0/1.")
    p.add_argument("--wave-file", default="", help="Path to wave JSON file for --run-wave-guards.")
    p.add_argument("--changed-files", nargs="*", default=[], help="Changed repo-relative files for --run-guards.")
    p.add_argument("--done-file", action="append", default=[], help="DONE.json path(s) to scan for test coverage.")
    p.add_argument("--tested-files", nargs="*", default=[], help="Explicitly tested file paths/targets for --run-guards.")
    p.add_argument("--harvest-friction", nargs="+", default=[], help="Ops run directory path(s) to harvest and replay.")
    p.add_argument("--out-receipt", default="", help="Optional output path for harvest friction JSON receipt.")
    return p


def _is_valid_wave_payload(wave_data: Any) -> bool:
    if isinstance(wave_data, list):
        return bool(wave_data) and all(isinstance(r, dict) for r in wave_data) and any(bool(r) for r in wave_data)
    if isinstance(wave_data, dict):
        if not wave_data:
            return False
        list_keys = ("records", "lanes", "conversations", "shifts", "entries")
        has_container_key = any(k in wave_data for k in list_keys)
        has_wave_flags = any(
            k in wave_data
            for k in ("hollow_chain", "chain_shape", "launch_spread_sec", "launch_stagger_sec")
        )
        if has_container_key:
            recs_found = 0
            for k in list_keys:
                if k in wave_data:
                    val = wave_data[k]
                    if not isinstance(val, list):
                        return False
                    if not all(isinstance(r, dict) for r in val):
                        return False
                    recs_found += sum(1 for r in val if r)
            return recs_found > 0 or has_wave_flags
        lane_keys = (
            "level",
            "tier",
            "slot",
            "name",
            "role",
            "conversation_id",
            "cid",
            "id",
            "steps",
            "step_count",
            "hollow_chain",
            "chain_shape",
            "launch_spread_sec",
            "launch_stagger_sec",
        )
        return any(k in wave_data for k in lane_keys)
    return False


def _collect_plan_target_paths(plan: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for ep in plan.get("epics") or []:
        if not isinstance(ep, dict):
            continue
        for g in ep.get("owned_globs") or []:
            if isinstance(g, str) and g.strip():
                targets.append(g.strip())
        for sub in ep.get("sub_issues") or []:
            if not isinstance(sub, dict):
                continue
            for g in sub.get("owned_globs") or []:
                if isinstance(g, str) and g.strip():
                    targets.append(g.strip())
    return targets


def _validate_proposal_immutable_rails(
    report: dict[str, Any],
    *,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    import_err = _facade_attr("_IMMUTABLE_RAIL_IMPORT_ERROR", _IMMUTABLE_RAIL_IMPORT_ERROR)
    if import_err is not None:
        raise RuntimeError(
            f"immutable_rails module unavailable (fail-closed): {import_err}"
        )
    plan = report.get("plan") if isinstance(report, dict) else None
    if not isinstance(plan, dict):
        return
    targets = _collect_plan_target_paths(plan)
    if targets:
        _assert_mutation_allowed = _facade_attr("assert_mutation_allowed", assert_mutation_allowed)
        _assert_mutation_allowed(
            targets,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        _run_self_test = _facade_attr("run_self_test", run_self_test)
        result = _run_self_test()
        if args.summary:
            print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(result, indent=2))
        return 0

    if args.run_guards:
        from .guard_compiler import run_prepush_guards
        _run_prepush_guards = _facade_attr("run_prepush_guards", run_prepush_guards)
        res = _run_prepush_guards(
            args.changed_files,
            repo_root=args.repo_root or None,
            done_paths=args.done_file or None,
            tested_files=args.tested_files or None,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    if args.run_wave_guards:
        if not args.wave_file:
            sys.stderr.write("error: --wave-file is required when using --run-wave-guards\n")
            return 2
        wf = Path(args.wave_file)
        if not wf.is_file():
            sys.stderr.write(f"error: --wave-file does not exist: {wf}\n")
            return 2
        try:
            wave_data = json.loads(wf.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"error: failed to parse --wave-file: {exc}\n")
            return 2
        if not _is_valid_wave_payload(wave_data):
            sys.stderr.write(
                "error: --wave-file must contain a non-empty wave object or list of lane records\n"
            )
            return 2
        from .guard_compiler import run_wave_guards
        _run_wave_guards = _facade_attr("run_wave_guards", run_wave_guards)
        res = _run_wave_guards(wave_data, repo_root=args.repo_root or None)
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    if args.harvest_friction:
        _harvest_friction_runs = _facade_attr("harvest_friction_runs", harvest_friction_runs)
        receipt = _harvest_friction_runs(
            args.harvest_friction,
            repo_root=args.repo_root or None,
            out_receipt_path=args.out_receipt or None,
        )
        if args.json:
            print(json.dumps(receipt, indent=2))
        else:
            summary = {
                "generated_utc": receipt["generated_utc"],
                "total_events": receipt["total_events"],
                "compiled_guards_count": receipt["compiled_guards_count"],
                "all_under_50ms": receipt["all_under_50ms"],
                "all_would_bounce": receipt["all_would_bounce"],
                "elapsed_ms": receipt["elapsed_ms"],
                "warnings_count": len(receipt["warnings"]),
            }
            print(json.dumps(summary, indent=2))
        return 0

    if not args.ops_dir:
        sys.stderr.write(
            "error: --ops-dir is required unless --self-test, --run-guards, or --harvest-friction is specified.\n"
        )
        return 2
    ops_path = Path(args.ops_dir)
    if not ops_path.exists() or not ops_path.is_dir():
        sys.stderr.write(f"error: --ops-dir does not exist or is not a directory: {ops_path}\n")
        return 2
    if args.min_frequency < 1:
        sys.stderr.write("error: --min-frequency must be >= 1.\n")
        return 2
    if args.challenger_k < 1:
        sys.stderr.write("error: --challenger-k must be >= 1.\n")
        return 2
    if not (args.timeout > 0):
        sys.stderr.write("error: --timeout must be > 0.\n")
        return 2
    hunt_enabled = bool(args.astra_borax_hunt or args.mode == "challenger")
    if hunt_enabled and not args.oracle_cmd.strip():
        sys.stderr.write("error: --oracle-cmd is required when --astra-borax-hunt or --mode challenger is specified.\n")
        return 2

    _generate_report = _facade_attr("generate_report", generate_report)
    report = _generate_report(ops_path, min_frequency=args.min_frequency, repo=args.repo)

    _validate_rails = _facade_attr("_validate_proposal_immutable_rails", _validate_proposal_immutable_rails)
    _rail_exc_cls = _facade_attr("ImmutableRailViolation", ImmutableRailViolation)
    _rail_exit_code = _facade_attr("IMMUTABLE_RAIL_EXIT_CODE", IMMUTABLE_RAIL_EXIT_CODE)
    try:
        _validate_rails(
            report,
            ops_dir=ops_path,
            repo_root=args.repo_root or None,
        )
    except _rail_exc_cls as exc:
        sys.stderr.write(f"error: immutable rail violation: {exc}\n")
        return _rail_exit_code
    except Exception as exc:
        sys.stderr.write(f"error: immutable rails validation failed (fail-closed): {exc}\n")
        return _rail_exit_code

    tournament_rc = 0
    if hunt_enabled:
        _run_borax_tournament = _facade_attr("run_borax_tournament", run_borax_tournament)
        bt = _run_borax_tournament(
            report,
            repo_root=args.repo_root or None,
            mode=args.mode,
            k=args.challenger_k,
            oracle_cmd=args.oracle_cmd,
            challenger_cmd=args.challenger_cmd,
            worktree_root=args.worktree_root,
            timeout=args.timeout,
        )
        report["borax_tournament"] = bt
        if not (
            bt.get("verdict") == "winner"
            and bt.get("cleanup_verified") is True
            and _is_int(bt.get("leaked_worktrees"))
            and bt.get("leaked_worktrees") == 0
            and _is_int(bt.get("leaked_refs"))
            and bt.get("leaked_refs") == 0
        ):
            tournament_rc = 1

    _render_markdown_brief = _facade_attr("render_markdown_brief", render_markdown_brief)
    if args.out_plan:
        _atomic_write_text(Path(args.out_plan), json.dumps(report["plan"], indent=2) + "\n")
    if args.out_md:
        _atomic_write_text(Path(args.out_md), _render_markdown_brief(report))
    if args.out_scars:
        scar_lines = [_scar_json_line(s) for s in report["scars"]]
        body = ("\n".join(scar_lines) + "\n") if scar_lines else ""
        _atomic_write_text(Path(args.out_scars), body)

    if args.summary:
        print(json.dumps(report["summary"], separators=(",", ":"), sort_keys=True))
    elif args.json:
        print(json.dumps(report, indent=2))
    elif not (args.out_plan or args.out_md or args.out_scars):
        print(_render_markdown_brief(report), end="")
    else:
        print(json.dumps(report["summary"], indent=2))
    return tournament_rc if hunt_enabled else 0


__all__ = [
    "_build_parser", "_collect_plan_target_paths", "_import_gh_board",
    "_is_valid_wave_payload", "_validate_proposal_immutable_rails",
    "build_wave_plan", "generate_report", "main", "render_markdown_brief",
    "run_self_test",
]
