#!/usr/bin/env python3
"""Deterministic Octopus Cycle orchestrator (Issue #1403).

Chains the Wave II discovery/evaluation loop:
  1. stage1_frontier_b       - possibility_frontier.py -> pick problem B
  2. stage2_sim_b            - anti_fractalpus_sim.py (regime=all)
  3. stage3_grand_exp_b      - grand_experiment_1397.py (Gen N vs Gen N+1)
  4. stage4_feedback_rerank_c - write feedback JSON from B -> rerank frontier -> pick distinct C
  5. stage4_sim_c            - anti_fractalpus_sim.py (seed+1, coupled_ambiguous_epic)
  6. stage4_grand_exp_c      - grand_experiment_1397.py (Gen N vs Gen N+1)
  7. stage4_ablation_c       - grand_experiment_1397.py (--ablate-discovery <A>)
  8. story                   - emit 5-line Shortest True Story (or REFUSED line)

Supports strict checkpointing and ``--resume`` skipping of completed stages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

FALLBACK_FRONTIER_SCRIPT = Path(
    r"D:\Fractalpus-ops\worktrees\council-frontier-1398\scripts\possibility_frontier.py"
)
FALLBACK_GRAND_EXP_SCRIPT = Path(
    r"D:\Fractalpus-ops\worktrees\council-grand-exp-1397\scripts\grand_experiment_1397.py"
)

EXECUTABLE_ABLATION_PROBES: dict[str, frozenset[str]] = {
    "graveyard_recall": frozenset({"graveyard_recall"}),
    "ci_failure_triage": frozenset({"ci_failure_triage", "ci_triage"}),
    "holdout_gate": frozenset({"holdout_gate"}),
    "prompt_retirement": frozenset({"prompt_retirement", "prompt_audit"}),
    "scar_bench": frozenset({"scar_bench"}),
}

STAGE_ORDER: tuple[str, ...] = (
    "stage1_frontier_b",
    "stage2_sim_b",
    "stage3_grand_exp_b",
    "stage4_feedback_rerank_c",
    "stage4_sim_c",
    "stage4_grand_exp_c",
    "stage4_ablation_c",
    "story",
)

DEFAULT_FROZEN_ISSUES: list[dict[str, Any]] = [
    {
        "number": 1001,
        "title": "Add graveyard recall index for retired hypotheses",
        "body": "Use graveyard_recall to surface prior failed experiments before re-running them.",
        "labels": ["capability", "graveyard_recall"],
    },
    {
        "number": 1002,
        "title": "Automate CI failure triage classification",
        "body": "Route flaky vs regression failures with ci_failure_triage and ci_triage heuristics.",
        "labels": ["capability", "ci_triage"],
    },
    {
        "number": 1003,
        "title": "Enforce holdout gate before promoting prompt updates",
        "body": "Block promotion when holdout_gate score drops and track scar_bench regressions.",
        "labels": ["capability", "holdout_gate", "scar_bench"],
    },
    {
        "number": 1004,
        "title": "Audit stale prompts for retirement",
        "body": "Run prompt_retirement and prompt_audit checks across active templates.",
        "labels": ["capability", "prompt_audit"],
    },
]


def _resolve_script(explicit: str | None, primary: Path, fallback: Path | None = None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    if primary.is_file():
        return primary.resolve()
    if fallback is not None and fallback.is_file():
        return fallback.resolve()
    return primary.resolve()


def _git_head_commit(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _compute_run_id(inputs: dict[str, Any]) -> str:
    payload = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _save_checkpoint(checkpoint_path: Path, checkpoint: dict[str, Any]) -> None:
    completed = [
        name
        for name in STAGE_ORDER
        if checkpoint.get("stages", {}).get(name, {}).get("status") == "completed"
    ]
    checkpoint["completed_stages"] = completed
    _write_json(checkpoint_path, checkpoint)


def _run_json_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _extract_hypotheses(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("hypotheses", "results", "items", "candidates"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _problem_summary(hyp: dict[str, Any] | None) -> dict[str, Any]:
    if not hyp:
        return {
            "issue_number": None,
            "issue_title": "",
            "problem_id": None,
            "matched_primitives": [],
            "score": 0.0,
        }
    return {
        "issue_number": hyp.get("issue_number", hyp.get("number")),
        "issue_title": hyp.get("issue_title", hyp.get("title", "")),
        "problem_id": hyp.get("problem_id", hyp.get("id")),
        "matched_primitives": hyp.get("matched_primitives", []),
        "score": hyp.get("score", 0.0),
    }


def _extract_metric(report: Any, key: str, default: float = 0.0) -> float:
    if not isinstance(report, dict):
        return default
    for container in (report, report.get("deltas"), report.get("summary"), report.get("metrics")):
        if isinstance(container, dict) and key in container:
            try:
                return float(container[key])
            except (TypeError, ValueError):
                continue
    return default


def _extract_task_deltas(report: Any, metric: str) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(report, dict):
        return out
    tasks = report.get("tasks")
    if isinstance(tasks, dict):
        for task_id, entry in tasks.items():
            if isinstance(entry, dict) and metric in entry:
                try:
                    out[task_id] = float(entry[metric])
                except (TypeError, ValueError):
                    pass
    return out


def _derive_capabilities(report: Any) -> list[str]:
    default_caps = [
        "graveyard_recall",
        "ci_triage",
        "holdout_gate",
        "scar_bench",
        "prompt_audit",
    ]
    if not isinstance(report, dict):
        return default_caps
    cap_delta = _extract_metric(report, "capability_delta", 0.0)
    if cap_delta <= 0:
        return []
    tasks = report.get("tasks")
    if isinstance(tasks, dict):
        found: list[str] = []
        for task_id, entry in tasks.items():
            if not isinstance(entry, dict):
                continue
            delta = entry.get("capability_delta", entry.get("delta", 0.0))
            try:
                if float(delta) > 0:
                    found.append(task_id)
            except (TypeError, ValueError):
                continue
        if found:
            return found
    return default_caps


def _ensure_frozen_issues(state_dir: Path, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    target = state_dir / "frozen_issues.json"
    if not target.is_file():
        _write_json(target, DEFAULT_FROZEN_ISSUES)
    return target.resolve()


def _is_completed(checkpoint: dict[str, Any], stage_name: str) -> bool:
    return checkpoint.get("stages", {}).get(stage_name, {}).get("status") == "completed"


def _record_failure(checkpoint_path: Path, checkpoint: dict[str, Any], stage_name: str, error: str) -> None:
    checkpoint.setdefault("stages", {})[stage_name] = {
        "status": "failed",
        "error": error[:1000],
    }
    _save_checkpoint(checkpoint_path, checkpoint)


def _format_story(
    problem_b: dict[str, Any],
    problem_c: dict[str, Any],
    ablate_discovery: str,
    b_cap_delta: float,
    b_fail_delta: float,
    cap_diff: float,
    fail_diff: float,
    gain_survived_removal: bool,
) -> tuple[list[str], str | None]:
    b_num = problem_b.get("issue_number")
    b_title = problem_b.get("issue_title") or "unknown"
    c_num = problem_c.get("issue_number")
    c_title = problem_c.get("issue_title") or "none"

    line1 = f"Yesterday we couldn't afford B (#{b_num} {b_title})."
    line2 = f"Today we invented A ({ablate_discovery})."
    line3 = f"A changed the price of B (capability_delta={b_cap_delta}, failure_delta={b_fail_delta})."
    line4 = f"We used the difference to discover C (#{c_num} {c_title})."
    if not gain_survived_removal:
        line5 = (
            f"Here is what happened in the universe where we never invented A: "
            f"capability_delta dropped by {cap_diff} and failures changed by {fail_diff}."
        )
        refused = None
    else:
        line5 = f"REFUSED: Gain survived removal of A (capability_delta_diff={cap_diff})."
        refused = line5
    return [line1, line2, line3, line4, line5], refused


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic Octopus Cycle orchestrator (Issue #1403)."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path (default: .)")
    parser.add_argument(
        "--state-dir",
        default=".ops/octopus_cycle_1403",
        help="State/checkpoint directory (default: .ops/octopus_cycle_1403)",
    )
    parser.add_argument("--resume", action="store_true", help="Resume from checkpoint.json")
    parser.add_argument("--issues-json", default=None, help="Optional frozen issues JSON path")
    parser.add_argument("--frontier-script", default=None, help="Path to possibility_frontier.py")
    parser.add_argument("--sim-script", default=None, help="Path to anti_fractalpus_sim.py")
    parser.add_argument("--grand-exp-script", default=None, help="Path to grand_experiment_1397.py")
    parser.add_argument("--ablate-discovery", default="graveyard_recall", help="Discovery to ablate")
    parser.add_argument(
        "--evidence-mode",
        choices=("simulated", "live"),
        default="simulated",
        help="Evidence mode passed to grand_experiment_1397.py",
    )
    parser.add_argument("--seed", type=int, default=42, help="Base deterministic seed")
    parser.add_argument("--budget", type=int, default=120, help="Simulation budget")
    parser.add_argument("--gen-n-ref", default="962a6a2", help="Git ref for Gen N")
    parser.add_argument("--gen-n1-ref", default="b7c7446", help="Git ref for Gen N+1")
    parser.add_argument("--since", default="v2.12.0", help="Starting git ref for frontier scan")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.ablate_discovery not in EXECUTABLE_ABLATION_PROBES:
        supported = ", ".join(sorted(EXECUTABLE_ABLATION_PROBES))
        print(
            f"ERROR: unsupported --ablate-discovery {args.ablate_discovery!r}. "
            f"Supported probes: {supported}",
            file=sys.stderr,
        )
        return 2
    repo_root = Path(args.repo_root).resolve()
    state_dir = Path(args.state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = state_dir / "checkpoint.json"

    issues_json = _ensure_frozen_issues(state_dir, args.issues_json)
    frontier_script = _resolve_script(
        args.frontier_script,
        repo_root / "scripts" / "possibility_frontier.py",
        FALLBACK_FRONTIER_SCRIPT,
    )
    sim_script = _resolve_script(
        args.sim_script,
        repo_root / "benchmarks" / "anti_fractalpus_sim.py",
    )
    grand_exp_script = _resolve_script(
        args.grand_exp_script,
        repo_root / "scripts" / "grand_experiment_1397.py",
        FALLBACK_GRAND_EXP_SCRIPT,
    )

    inputs = {
        "repo_root": str(repo_root),
        "issues_json": str(issues_json),
        "frontier_script": str(frontier_script),
        "sim_script": str(sim_script),
        "grand_exp_script": str(grand_exp_script),
        "ablate_discovery": args.ablate_discovery,
        "evidence_mode": args.evidence_mode,
        "seed": args.seed,
        "budget": args.budget,
        "gen_n_ref": args.gen_n_ref,
        "gen_n1_ref": args.gen_n1_ref,
        "since": args.since,
    }

    if args.resume and checkpoint_path.is_file():
        checkpoint = _load_json(checkpoint_path)
        checkpoint.setdefault("stages", {})
        checkpoint["skipped_stages_on_resume"] = []
    else:
        checkpoint = {
            "parent_run_id": _compute_run_id(inputs),
            "repo_root": str(repo_root),
            "head_commit": _git_head_commit(repo_root),
            "inputs": inputs,
            "stages": {},
            "completed_stages": [],
            "skipped_stages_on_resume": [],
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    stages: dict[str, Any] = checkpoint["stages"]
    skipped: list[str] = checkpoint["skipped_stages_on_resume"]

    def should_skip(name: str) -> bool:
        if args.resume and _is_completed(checkpoint, name):
            skipped.append(name)
            return True
        return False

    # 1. stage1_frontier_b
    if not should_skip("stage1_frontier_b"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(frontier_script),
                "--issues-json",
                str(issues_json),
                "--since",
                args.since,
                "--format",
                "json",
            ],
            cwd=repo_root,
        )
        if rc != 0:
            _record_failure(checkpoint_path, checkpoint, "stage1_frontier_b", err or out or f"exit {rc}")
            return 1
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            _record_failure(checkpoint_path, checkpoint, "stage1_frontier_b", f"invalid JSON: {exc}")
            return 1
        hyps = _extract_hypotheses(data)
        problem_b = _problem_summary(hyps[0] if hyps else None)
        stages["stage1_frontier_b"] = {
            "status": "completed",
            "problem_b": problem_b,
            "hypothesis_count": len(hyps),
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    problem_b = stages["stage1_frontier_b"]["problem_b"]

    # 2. stage2_sim_b
    if not should_skip("stage2_sim_b"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(sim_script),
                "--seed",
                str(args.seed),
                "--budget",
                str(args.budget),
                "--regime",
                "all",
                "--format",
                "json",
            ],
            cwd=repo_root,
        )
        if rc != 0:
            _record_failure(checkpoint_path, checkpoint, "stage2_sim_b", err or out or f"exit {rc}")
            return 1
        try:
            sim_b = json.loads(out)
        except json.JSONDecodeError as exc:
            _record_failure(checkpoint_path, checkpoint, "stage2_sim_b", f"invalid JSON: {exc}")
            return 1
        stages["stage2_sim_b"] = {
            "status": "completed",
            "result": sim_b,
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    # 3. stage3_grand_exp_b
    grand_exp_b_path = state_dir / "grand_exp_b.json"
    if not should_skip("stage3_grand_exp_b"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(grand_exp_script),
                "--json-out",
                str(grand_exp_b_path),
                "--gen-n-ref",
                args.gen_n_ref,
                "--gen-n1-ref",
                args.gen_n1_ref,
                "--repo-root",
                str(repo_root),
                "--evidence-mode",
                args.evidence_mode,
            ],
            cwd=repo_root,
        )
        if rc != 0 or not grand_exp_b_path.is_file():
            _record_failure(
                checkpoint_path,
                checkpoint,
                "stage3_grand_exp_b",
                err or out or f"exit {rc} (missing {grand_exp_b_path})",
            )
            return 1
        report_b = _load_json(grand_exp_b_path)
        stages["stage3_grand_exp_b"] = {
            "status": "completed",
            "json_out": str(grand_exp_b_path),
            "capability_delta": _extract_metric(report_b, "capability_delta", 0.0),
            "failure_delta": _extract_metric(report_b, "failure_delta", 0.0),
            "cost_delta": _extract_metric(report_b, "cost_delta", 0.0),
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    # 4. stage4_feedback_rerank_c
    feedback_path = state_dir / "feedback_from_b.json"
    if not should_skip("stage4_feedback_rerank_c"):
        report_b = _load_json(grand_exp_b_path) if grand_exp_b_path.is_file() else {}
        penalized = (
            [problem_b["issue_number"]] if problem_b.get("issue_number") is not None else []
        )
        feedback = {
            "capabilities": _derive_capabilities(report_b),
            "cost_deltas": _extract_task_deltas(report_b, "cost_delta")
            or {"overall": _extract_metric(report_b, "cost_delta", 0.0)},
            "failure_deltas": _extract_task_deltas(report_b, "failure_delta")
            or {"overall": _extract_metric(report_b, "failure_delta", 0.0)},
            "penalized_issues": penalized,
        }
        _write_json(feedback_path, feedback)
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(frontier_script),
                "--issues-json",
                str(issues_json),
                "--since",
                args.since,
                "--feedback-json",
                str(feedback_path),
                "--format",
                "json",
            ],
            cwd=repo_root,
        )
        if rc != 0:
            _record_failure(checkpoint_path, checkpoint, "stage4_feedback_rerank_c", err or out or f"exit {rc}")
            return 1
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            _record_failure(checkpoint_path, checkpoint, "stage4_feedback_rerank_c", f"invalid JSON: {exc}")
            return 1
        hyps = _extract_hypotheses(data)
        b_num = problem_b.get("issue_number")
        b_pid = problem_b.get("problem_id")
        distinct_c: dict[str, Any] | None = None
        for h in hyps:
            h_num = h.get("issue_number", h.get("number"))
            h_pid = h.get("problem_id", h.get("id"))
            if (b_num is not None and h_num != b_num) or (b_pid is not None and h_pid != b_pid):
                distinct_c = h
                break
        problem_c = _problem_summary(distinct_c)
        stages["stage4_feedback_rerank_c"] = {
            "status": "completed",
            "feedback_json": str(feedback_path),
            "problem_c": problem_c,
            "distinct_c_found": distinct_c is not None,
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    problem_c = stages["stage4_feedback_rerank_c"]["problem_c"]

    # 5. stage4_sim_c
    if not should_skip("stage4_sim_c"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(sim_script),
                "--seed",
                str(args.seed + 1),
                "--budget",
                str(args.budget),
                "--regime",
                "coupled_ambiguous_epic",
                "--format",
                "json",
            ],
            cwd=repo_root,
        )
        if rc != 0:
            _record_failure(checkpoint_path, checkpoint, "stage4_sim_c", err or out or f"exit {rc}")
            return 1
        try:
            sim_c = json.loads(out)
        except json.JSONDecodeError as exc:
            _record_failure(checkpoint_path, checkpoint, "stage4_sim_c", f"invalid JSON: {exc}")
            return 1
        stages["stage4_sim_c"] = {
            "status": "completed",
            "result": sim_c,
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    # 6. stage4_grand_exp_c
    grand_exp_c_path = state_dir / "grand_exp_c.json"
    if not should_skip("stage4_grand_exp_c"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(grand_exp_script),
                "--json-out",
                str(grand_exp_c_path),
                "--gen-n-ref",
                args.gen_n_ref,
                "--gen-n1-ref",
                args.gen_n1_ref,
                "--repo-root",
                str(repo_root),
                "--evidence-mode",
                args.evidence_mode,
            ],
            cwd=repo_root,
        )
        if rc != 0 or not grand_exp_c_path.is_file():
            _record_failure(
                checkpoint_path,
                checkpoint,
                "stage4_grand_exp_c",
                err or out or f"exit {rc} (missing {grand_exp_c_path})",
            )
            return 1
        report_c = _load_json(grand_exp_c_path)
        stages["stage4_grand_exp_c"] = {
            "status": "completed",
            "json_out": str(grand_exp_c_path),
            "capability_delta": _extract_metric(report_c, "capability_delta", 0.0),
            "failure_delta": _extract_metric(report_c, "failure_delta", 0.0),
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    # 7. stage4_ablation_c
    grand_exp_abl_path = state_dir / "grand_exp_ablation_c.json"
    if not should_skip("stage4_ablation_c"):
        rc, out, err = _run_json_cmd(
            [
                sys.executable,
                str(grand_exp_script),
                "--json-out",
                str(grand_exp_abl_path),
                "--gen-n-ref",
                args.gen_n_ref,
                "--gen-n1-ref",
                args.gen_n1_ref,
                "--repo-root",
                str(repo_root),
                "--evidence-mode",
                args.evidence_mode,
                "--ablate-discovery",
                args.ablate_discovery,
            ],
            cwd=repo_root,
        )
        if rc != 0 or not grand_exp_abl_path.is_file():
            _record_failure(
                checkpoint_path,
                checkpoint,
                "stage4_ablation_c",
                err or out or f"exit {rc} (missing {grand_exp_abl_path})",
            )
            return 1
        report_c = _load_json(grand_exp_c_path) if grand_exp_c_path.is_file() else {}
        report_abl = _load_json(grand_exp_abl_path)
        c_cap = _extract_metric(report_c, "capability_delta", 0.0)
        c_fail = _extract_metric(report_c, "failure_delta", 0.0)
        abl_cap = _extract_metric(report_abl, "capability_delta", 0.0)
        abl_fail = _extract_metric(report_abl, "failure_delta", 0.0)
        raw_cap_diff = round(c_cap - abl_cap, 6)
        raw_fail_diff = round(abl_fail - c_fail, 6)
        matched_c_primitives = list(problem_c.get("matched_primitives", []))
        probe_aliases = EXECUTABLE_ABLATION_PROBES[args.ablate_discovery]
        causal_link_to_c = bool(set(matched_c_primitives) & probe_aliases)
        if not causal_link_to_c:
            cap_diff = 0.0
            fail_diff = 0.0
            gain_survived_removal = True
        else:
            cap_diff = raw_cap_diff
            fail_diff = raw_fail_diff
            gain_survived_removal = abl_cap >= c_cap
        stages["stage4_ablation_c"] = {
            "status": "completed",
            "json_out": str(grand_exp_abl_path),
            "ablate_discovery": args.ablate_discovery,
            "ablation_mode": "executed_without_discovery",
            "causal_link_to_c": causal_link_to_c,
            "matched_c_primitives": matched_c_primitives,
            "raw_capability_delta_diff": raw_cap_diff,
            "raw_failure_delta_diff": raw_fail_diff,
            "capability_delta_diff": cap_diff,
            "failure_delta_diff": fail_diff,
            "gain_survived_removal": gain_survived_removal,
        }
        _save_checkpoint(checkpoint_path, checkpoint)

    # 8. story
    if not should_skip("story"):
        b_cap = stages["stage3_grand_exp_b"]["capability_delta"]
        b_fail = stages["stage3_grand_exp_b"]["failure_delta"]
        abl = stages["stage4_ablation_c"]
        lines, refused = _format_story(
            problem_b=problem_b,
            problem_c=problem_c,
            ablate_discovery=args.ablate_discovery,
            b_cap_delta=b_cap,
            b_fail_delta=b_fail,
            cap_diff=abl["capability_delta_diff"],
            fail_diff=abl["failure_delta_diff"],
            gain_survived_removal=abl["gain_survived_removal"],
        )
        stages["story"] = {
            "status": "completed",
            "lines": lines,
            "refused_sentence": refused,
        }
        _save_checkpoint(checkpoint_path, checkpoint)
    else:
        _save_checkpoint(checkpoint_path, checkpoint)

    story_stage = stages["story"]
    if args.format == "json":
        payload = {
            "parent_run_id": checkpoint["parent_run_id"],
            "checkpoint_path": str(checkpoint_path),
            "completed_stages": checkpoint["completed_stages"],
            "skipped_stages_on_resume": checkpoint["skipped_stages_on_resume"],
            "story_lines": story_stage["lines"],
            "refused_sentence": story_stage["refused_sentence"],
            "problem_b": problem_b,
            "problem_c": problem_c,
            "ablation": stages["stage4_ablation_c"],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for line in story_stage["lines"]:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
