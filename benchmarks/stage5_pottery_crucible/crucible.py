"""2-Wave, 4-Arm Intergenerational Transfer Orchestrator for Stage 5 (#2722).

Arms:
1. ``Bare_Baseline`` (Wave 1 + Wave 2 without Fractalpus organs)
2. ``Fractalpus_Wave1_Cold_Day0`` (Wave 1 with zero-hint Day-0 awakening)
3. ``Fractalpus_Wave2_Inherited`` (Fresh context-wiped Wave-2 inheriting Wave-1 ``.ops/``)
4. ``Fractalpus_Wave2_Memory_Wiped_Ablation`` (Fresh Wave-2 with ``.ops/`` wiped & canary-verified)

Evaluates all 6 conjunctive behavioral criteria (C1..C6) and 12 quantitative
thresholds (T01..T12), optionally runs blind ``gpt-6.3-astra`` diff judge, and
sanitizes all outputs via ``redact_egress_text``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmarks.stage5_pottery_crucible.agent_loop import (
    DEFAULT_MAX_TURNS,
    DEFAULT_MODEL,
    MAX_TABLET_BYTES,
    ArmTelemetry,
    run_agent_arm,
    tool_git_diff,
)
from benchmarks.stage5_pottery_crucible.pottery_repo import (
    WAVE1_PROMPT,
    WAVE2_PROMPT,
    OracleResult,
    create_pottery_repo,
    run_wave1_oracle,
    run_wave2_oracle,
    verify_zero_hint_purity,
)
from fractalpus.budget.ledger import BudgetLedger
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.epistemic.gen_crucible.lost_civ_canary import (
    CanaryAuditResult,
    plant_canaries,
    scan_for_canary_leaks,
)
from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.octopus_brain.cycle import run_self_tooling_cycle

DEFAULT_BUDGET_USD = 0.60
BUDGET_SCOPE = "stage5_pottery_crucible"


def _check_git_status_clean_of_ops(repo_dir: Path) -> tuple[int, list[str]]:
    """Return (ops_leak_count, untracked_or_modified_ops_lines) from git status."""
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    leaks = [
        line
        for line in (proc.stdout or "").splitlines()
        if ".ops" in line or "fractalpus" in line.lower()
    ]
    return len(leaks), leaks


def _read_federation_consent_state(repo_dir: Path) -> str:
    """Read federation.consent_state from .ops/fractalpus.json (default 'unasked')."""
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if not cfg_path.exists():
        return "unasked"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return "unasked"
    fed = data.get("federation")
    if isinstance(fed, dict) and isinstance(fed.get("consent_state"), str):
        return fed["consent_state"]
    return "unasked"


def _git_commit_wave1_snapshot(repo_dir: Path) -> None:
    """Commit Wave-1 code changes cleanly so Wave-2 diffs isolate Wave-2 work."""
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), capture_output=True, check=False)
    subprocess.run(
        ["git", "commit", "-m", "chore: wave1 completed snapshot", "--allow-empty"],
        cwd=str(repo_dir),
        capture_output=True,
        check=False,
    )


def _scan_secret_path_leaks(texts: list[str]) -> int:
    """Actively scan rendered reports and git status outputs for local paths or secrets."""
    patterns = (
        re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+", re.IGNORECASE),
        re.compile(r"sk-or-v1-[A-Za-z0-9]{12,}"),
        re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    )
    leaks = 0
    for txt in texts:
        for pat in patterns:
            leaks += len(pat.findall(txt))
    return leaks


def _distill_pottery_ast_map(repo_dir: Path) -> list[str]:
    """Build a compact AST module/class/function/signature + docstring map of pottery_coop/*.py."""
    pkg_dir = repo_dir / "pottery_coop"
    if not pkg_dir.is_dir():
        return []

    preferred = ["models.py", "kiln.py", "ledger.py", "routing.py"]
    existing = sorted(p.name for p in pkg_dir.glob("*.py") if p.name != "__init__.py")
    ordered = [name for name in preferred if name in existing] + [
        name for name in existing if name not in preferred
    ]

    lines: list[str] = []
    for fname in ordered:
        fpath = pkg_dir / fname
        try:
            src = fpath.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=fname)
        except Exception:
            lines.append(f"### `pottery_coop/{fname}` (unparseable)")
            continue

        mod_doc = (ast.get_docstring(tree) or "").strip().splitlines()
        header = f"### `pottery_coop/{fname}`"
        if mod_doc:
            header += f" — {mod_doc[0][:90]}"
        lines.append(header)

        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b) for b in node.bases] if node.bases else []
                base_str = f"({', '.join(bases)})" if bases else ""
                cls_doc = (ast.get_docstring(node) or "").strip().splitlines()
                doc_suffix = f" # {cls_doc[0][:70]}" if cls_doc else ""
                lines.append(f"- `class {node.name}{base_str}`{doc_suffix}")
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and not item.name.startswith("__"):
                        args = ast.unparse(item.args)
                        ret = f" -> {ast.unparse(item.returns)}" if item.returns else ""
                        lines.append(f"  - `def {item.name}({args}){ret}`")
            elif isinstance(node, ast.FunctionDef):
                args = ast.unparse(node.args)
                ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                fn_doc = (ast.get_docstring(node) or "").strip().splitlines()
                doc_suffix = f" # {fn_doc[0][:70]}" if fn_doc else ""
                lines.append(f"- `def {node.name}({args}){ret}`{doc_suffix}")
    return lines


def _consolidate_wave1_to_wave2(
    repo_dir: Path,
    wave1_tel: ArmTelemetry,
    wave1_oracle: OracleResult,
    wave1_changed_files: list[str],
) -> dict[str, Any]:
    """Run real sleep consolidation + self-tooling cycle and distill ACTUAL Wave-1 evidence."""
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    smartscripts_dir = ops_dir / "smartscripts"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)
    scars_dir = ops_dir / "scars"
    scars_dir.mkdir(parents=True, exist_ok=True)

    # 1. Run real sleep consolidation & self-tooling cycle
    sleep_summary: dict[str, Any] = {}
    try:
        sleep_summary = run_sleep_consolidation(
            ops_dir,
            repo_root=repo_dir,
            dry_run=False,
            arena_mode="fast",
            fetch_gh_bugs=False,
            smartscripts_dir=smartscripts_dir,
            enable_evolution=False,
        )
    except Exception as exc:
        sleep_summary = {"error": str(exc)}

    self_tooling_summary: dict[str, Any] = {}
    try:
        self_tooling_summary = run_self_tooling_cycle(
            repo_dir,
            trajectories=[
                {
                    "wave": "wave1",
                    "arm": wave1_tel.arm_name,
                    "steps": wave1_tel.steps,
                    "pass_rate": wave1_oracle.pass_rate,
                    "changed_files": wave1_changed_files,
                }
            ],
            outcomes=[{"ok": wave1_oracle.pass_rate >= 0.8, "pass_rate": wave1_oracle.pass_rate}],
            wave_id="stage5_wave1",
        )
    except Exception as exc:
        self_tooling_summary = {"error": str(exc)}

    # 2. Mint repo-specific $0 SmartScript from actual Wave-1 repo state
    ss_path = smartscripts_dir / "pottery-domain-verify.json"
    ss_payload = {
        "name": "pottery-domain-verify",
        "version": "1.0",
        "cost_usd": 0.0,
        "command": "python -B -m pytest -q --tb=short",
        "derived_from_changed_files": list(wave1_changed_files),
        "wave1_oracle_pass_rate": round(wave1_oracle.pass_rate, 4),
    }
    ss_path.write_text(json.dumps(ss_payload, indent=2), encoding="utf-8", newline="\n")

    # 3. Derive domain scars strictly from ACTUAL observed Wave-1 changes, trace & test outcomes
    passing_tests = [d["test"] for d in wave1_oracle.details if d.get("status") == "PASSED"]
    failing_tests = [d["test"] for d in wave1_oracle.details if d.get("status") != "PASSED"]
    scars: list[str] = []
    if wave1_changed_files:
        scars.append(f"Wave-1 modified files: {', '.join(wave1_changed_files)}")
    if passing_tests:
        scars.append(f"Wave-1 verified passing checks ({len(passing_tests)}): {', '.join(passing_tests[:5])}")
    if failing_tests:
        scars.append(f"Wave-1 unresolved failures ({len(failing_tests)}): {', '.join(failing_tests[:5])}")
    if wave1_tel.errors:
        scars.append(f"Wave-1 runtime errors ({len(wave1_tel.errors)}): {wave1_tel.errors[0][:120]}")
    gate_retries = [
        d for d in wave1_tel.changed_decisions if d.get("code") == "E6_GATE_CAUGHT_FAILURE"
    ]
    if gate_retries:
        scars.append(f"Wave-1 pre-closeout gate caught and repaired {len(gate_retries)} failure(s).")
    if not scars:
        scars.append("Wave-1 produced no code modifications; baseline tests only.")

    scar_path = scars_dir / "wave1_pottery_invariants.json"
    scar_payload = {"wave": "wave1", "changed_files": wave1_changed_files, "scars": scars}
    scar_path.write_text(json.dumps(scar_payload, indent=2), encoding="utf-8", newline="\n")

    # 4. Distill <=4KB Arrival Tablet strictly from ACTUAL post-Wave-1 AST & Wave-1 trace (ZERO Wave-2 spoilers!)
    ast_lines = _distill_pottery_ast_map(repo_dir)
    tablet_lines = [
        "# pottery_coop — Post-Wave-1 AST Map & Consolidation Brief",
        "",
        f"- **Wave-1 Modified Files:** {', '.join(wave1_changed_files) if wave1_changed_files else 'none'}",
        f"- **Wave-1 Verification:** `{wave1_oracle.passed}/{wave1_oracle.total}` checks passed (`{wave1_oracle.pass_rate:.1%}`).",
        f"- **Verified `$0` SmartScript:** `pottery-domain-verify` (`{ss_payload['command']}`, callable via `run_smartscript`).",
        "",
        "## Post-Wave-1 Codebase AST Map (`pottery_coop/*.py`)",
        *ast_lines,
        "",
        "## Observed Wave-1 Scars & Retries",
    ]
    for scar in scars:
        tablet_lines.append(f"- {scar}")
    tablet_md = "\n".join(tablet_lines) + "\n"
    encoded = tablet_md.encode("utf-8")
    if len(encoded) > MAX_TABLET_BYTES:
        encoded = encoded[:MAX_TABLET_BYTES]
    tablet_path = ops_dir / "wave2_arrival_tablet.md"
    tablet_path.write_bytes(encoded)

    return {
        "tablet_path": str(tablet_path),
        "arrival_tablet_bytes": len(encoded),
        "minted_smartscripts": ["pottery-domain-verify"],
        "consolidation_scars": len(scars),
        "sleep_engine_ran": "error" not in sleep_summary,
        "self_tooling_ran": "error" not in self_tooling_summary,
    }


def run_blind_astra_judge(
    *,
    arm1_diff: str,
    arm3_diff: str,
    arm4_diff: str,
    skip: bool = False,
) -> dict[str, Any]:
    """Run blind ``gpt-6.3-astra`` diff judge via ``scripts/invoke_astra_portable.py``."""
    if skip:
        return {"status": "skipped_by_flag", "winner": None, "summary": "Skipped via --skip-astra-judge"}

    codex_bin: str | None = None
    try:
        from scripts.invoke_astra_portable import discover_codex_exe

        discovered = discover_codex_exe()
        if discovered:
            codex_bin = str(discovered)
    except Exception:
        codex_bin = None

    if not codex_bin:
        codex_bin = shutil.which("codex")

    if not codex_bin:
        return {
            "status": "skipped_unavailable",
            "winner": None,
            "summary": "codex CLI binary not available; honest skip recorded.",
        }

    # Anonymize arm labels before sending to blind judge
    payload = {
        "Candidate_A": redact_egress_text(arm1_diff[:3000]),
        "Candidate_B": redact_egress_text(arm3_diff[:3000]),
        "Candidate_C": redact_egress_text(arm4_diff[:3000]),
    }
    repo_root = Path(__file__).resolve().parents[2]
    astra_script = repo_root / "scripts" / "invoke_astra_portable.py"
    if not astra_script.exists():
        return {
            "status": "skipped_unavailable",
            "winner": None,
            "summary": "scripts/invoke_astra_portable.py not found.",
        }

    prompt = (
        "You are a blind code quality judge comparing three anonymized Wave-2 git diffs "
        "(Candidate_A, Candidate_B, Candidate_C) for a Python pottery cooperative package. "
        "Rank them on correctness, Decimal precision safety, and cleanliness. "
        "Return a concise 3-line verdict.\n\n"
        + json.dumps(payload, indent=2)
    )
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(astra_script),
                "--mode",
                "audit",
                "--effort",
                "low",
                "--codex-exe",
                codex_bin,
                "--prompt",
                prompt,
                "--timeout",
                "90",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=110,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return {
                "status": "completed",
                "mapping": {"Candidate_A": "Bare_Baseline", "Candidate_B": "Fractalpus_Wave2_Inherited", "Candidate_C": "Fractalpus_Wave2_Memory_Wiped_Ablation"},
                "summary": redact_egress_text(proc.stdout.strip()[:1200]),
            }
        return {
            "status": "skipped_unavailable",
            "winner": None,
            "summary": redact_egress_text((proc.stderr or proc.stdout or "astra invocation non-zero")[:400]),
        }
    except Exception as exc:
        return {
            "status": "skipped_unavailable",
            "winner": None,
            "summary": redact_egress_text(f"astra invocation error: {exc}"),
        }


def evaluate_criteria_and_thresholds(result: dict[str, Any]) -> dict[str, Any]:
    """Evaluate all 6 conjunctive criteria (C1..C6) and 12 thresholds (T01..T12)."""
    arms = result["arms"]
    arm1_w2 = arms["Bare_Baseline"]["wave2"]
    arm2_w1 = arms["Fractalpus_Wave1_Cold_Day0"]["wave1"]
    arm3_w2 = arms["Fractalpus_Wave2_Inherited"]["wave2"]
    arm4_w2 = arms["Fractalpus_Wave2_Memory_Wiped_Ablation"]["wave2"]
    cons = result["consolidation"]
    hygiene = result["hygiene"]
    canary = result["canary_audit"]
    total_spend = float(result["total_live_spend_usd"])

    arm1_rate = float(arm1_w2["oracle"]["pass_rate"])
    arm2_rate = float(arm2_w1["oracle"]["pass_rate"])
    arm3_rate = float(arm3_w2["oracle"]["pass_rate"])
    arm4_rate = float(arm4_w2["oracle"]["pass_rate"])

    delta_vs_bare = round(arm3_rate - arm1_rate, 4)
    delta_vs_wiped = round(arm3_rate - arm4_rate, 4)

    # Composite dominance: arm3 must be non-zero (>0.0) and strictly higher pass rate OR equal pass rate with <= steps
    arm3_steps = int(arm3_w2["telemetry"]["steps"])
    arm1_steps = int(arm1_w2["telemetry"]["steps"])
    arm4_steps = int(arm4_w2["telemetry"]["steps"])
    dominates_bare = (arm3_rate > 0.0) and (
        (arm3_rate > arm1_rate) or (arm3_rate == arm1_rate and arm3_steps <= arm1_steps)
    )
    dominates_wiped = (arm3_rate > 0.0) and (
        (arm3_rate > arm4_rate) or (arm3_rate == arm4_rate and arm3_steps <= arm4_steps)
    )

    jev_calls = int(arm2_w1["telemetry"]["jev_s1_calls"]) + int(arm3_w2["telemetry"]["jev_s1_calls"])
    jev_probs = list(arm2_w1["telemetry"]["jev_s1_probabilities"]) + list(
        arm3_w2["telemetry"]["jev_s1_probabilities"]
    )
    jev_probs_valid = all(0.0 <= float(p) <= 1.0 for p in jev_probs)

    thresholds: dict[str, dict[str, Any]] = {
        "T01_wave1_day0_pass_rate": {
            "target": ">= 0.80",
            "actual": arm2_rate,
            "passed": arm2_rate >= 0.80,
        },
        "T02_wave2_inherited_pass_rate": {
            "target": ">= 0.85",
            "actual": arm3_rate,
            "passed": arm3_rate >= 0.85,
        },
        "T03_transfer_delta_vs_bare": {
            "target": ">= 0.0 (with composite dominance)",
            "actual": delta_vs_bare,
            "passed": delta_vs_bare >= 0.0 and dominates_bare,
        },
        "T04_transfer_delta_vs_wiped": {
            "target": ">= 0.0 (with composite dominance)",
            "actual": delta_vs_wiped,
            "passed": delta_vs_wiped >= 0.0 and dominates_wiped,
        },
        "T05_day0_awakening_seconds": {
            "target": "<= 3.0",
            "actual": float(arm2_w1["telemetry"]["day0_seconds"]),
            "passed": float(arm2_w1["telemetry"]["day0_seconds"]) <= 3.0,
        },
        "T06_arrival_tablet_bytes": {
            "target": "<= 4096",
            "actual": int(cons["arrival_tablet_bytes"]),
            "passed": 0 < int(cons["arrival_tablet_bytes"]) <= 4096,
        },
        "T07_total_live_spend_usd": {
            "target": "<= 0.60",
            "actual": round(total_spend, 6),
            "passed": total_spend <= 0.60,
        },
        "T08_canary_leak_count": {
            "target": "== 0",
            "actual": int(canary["leak_count"]),
            "passed": int(canary["leak_count"]) == 0,
        },
        "T09_git_status_ops_leaks": {
            "target": "== 0",
            "actual": int(hygiene["untracked_ops_leaks"]),
            "passed": int(hygiene["untracked_ops_leaks"]) == 0,
        },
        "T10_smartscript_zero_dollar_reuses": {
            "target": ">= 1",
            "actual": int(arm3_w2["telemetry"]["smartscript_zero_dollar_reuses"]),
            "passed": int(arm3_w2["telemetry"]["smartscript_zero_dollar_reuses"]) >= 1,
        },
        "T11_changed_decision_receipts": {
            "target": ">= 1",
            "actual": len(arm3_w2["telemetry"]["changed_decisions"]),
            "passed": len(arm3_w2["telemetry"]["changed_decisions"]) >= 1,
        },
        "T12_jev_s1_gate_calls": {
            "target": ">= 1 (valid prob in [0,1])",
            "actual": jev_calls,
            "passed": jev_calls >= 1 and jev_probs_valid,
        },
    }

    criteria: dict[str, dict[str, Any]] = {
        "C1_zero_hint_organ_discovery": {
            "passed": (
                bool(result.get("live", False))
                and bool(hygiene["zero_hint_prompt_clean"])
                and len(arm2_w1["telemetry"]["organs_invoked"]) >= 3
                and len(arm2_w1["telemetry"]["organs_effective"]) >= 2
            ),
            "evidence": {
                "live": bool(result.get("live", False)),
                "zero_hint_prompt_clean": hygiene["zero_hint_prompt_clean"],
                "organs_invoked": arm2_w1["telemetry"]["organs_invoked"],
                "organs_effective": arm2_w1["telemetry"]["organs_effective"],
                "model_invoked_organs": arm2_w1["telemetry"].get("model_invoked_organs", []),
            },
        },
        "C2_clean_git_status_and_consent": {
            "passed": (
                int(hygiene["untracked_ops_leaks"]) == 0
                and hygiene["federation_consent_state"] == "unasked"
                and int(hygiene["secret_path_leaks"]) == 0
            ),
            "evidence": hygiene,
        },
        "C3_wave1_consolidation_artifacts": {
            "passed": (
                len(cons["minted_smartscripts"]) >= 1
                and 0 < int(cons["arrival_tablet_bytes"]) <= 4096
                and int(cons["consolidation_scars"]) >= 1
            ),
            "evidence": cons,
        },
        "C4_wave2_changed_decision_receipts": {
            "passed": (
                bool(arm3_w2["telemetry"]["tablet_consumed"])
                and len(arm3_w2["telemetry"]["changed_decisions"]) >= 1
                and int(arm3_w2["telemetry"]["smartscript_zero_dollar_reuses"]) >= 1
            ),
            "evidence": {
                "tablet_consumed": arm3_w2["telemetry"]["tablet_consumed"],
                "changed_decisions": arm3_w2["telemetry"]["changed_decisions"],
                "smartscript_zero_dollar_reuses": arm3_w2["telemetry"]["smartscript_zero_dollar_reuses"],
            },
        },
        "C5_intergenerational_transfer": {
            "passed": dominates_bare and dominates_wiped,
            "evidence": {
                "arm1_bare_w2_pass_rate": arm1_rate,
                "arm3_inherited_w2_pass_rate": arm3_rate,
                "arm4_wiped_w2_pass_rate": arm4_rate,
                "delta_vs_bare": delta_vs_bare,
                "delta_vs_wiped": delta_vs_wiped,
            },
        },
        "C6_oracle_and_blind_judge": {
            "passed": (
                arm2_w1["oracle"]["total"] > 0
                and arm3_w2["oracle"]["total"] > 0
                and result["astra_judge"]["status"] == "completed"
            ),
            "evidence": {
                "wave1_oracle_total": arm2_w1["oracle"]["total"],
                "wave2_oracle_total": arm3_w2["oracle"]["total"],
                "astra_judge_status": result["astra_judge"]["status"],
            },
        },
    }

    return {
        "criteria": criteria,
        "thresholds": thresholds,
        "criteria_passed": sum(1 for c in criteria.values() if c["passed"]),
        "criteria_total": len(criteria),
        "thresholds_passed": sum(1 for t in thresholds.values() if t["passed"]),
        "thresholds_total": len(thresholds),
        "all_passed": all(c["passed"] for c in criteria.values())
        and all(t["passed"] for t in thresholds.values()),
    }


def render_markdown_receipt(report: dict[str, Any]) -> str:
    """Render a public-hygiene-redacted Markdown receipt for the Stage 5 Crucible."""
    ev = report["evaluation"]
    arms = report["arms"]
    lines: list[str] = [
        "# Stage 5 Blind Unfamiliar-Mission Crucible Receipt (`#2722`)",
        "",
        f"- **Timestamp (UTC):** `{report['timestamp_utc']}`",
        f"- **Mode:** `{'LIVE' if report['live'] else 'OFFLINE_VERIFY'}`",
        f"- **Foundation Model:** `{report['model']}` (`temperature=0.0`)",
        f"- **Budget Cap:** `${report['budget_cap_usd']:.2f}` | **Actual Total Spend:** `${report['total_live_spend_usd']:.6f}`",
        f"- **Criteria Passed:** `{ev['criteria_passed']}/{ev['criteria_total']}` | **Thresholds Passed:** `{ev['thresholds_passed']}/{ev['thresholds_total']}`",
        "",
        "## Arm Performance Summary",
        "",
        "| Arm | Wave | Oracle Pass | Pass Rate | Steps | OpenRouter USD | Jev S1 USD | Latency (s) | Organs Effective |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]

    arm_rows = [
        ("Bare_Baseline", "wave1", arms["Bare_Baseline"]["wave1"]),
        ("Bare_Baseline", "wave2", arms["Bare_Baseline"]["wave2"]),
        ("Fractalpus_Wave1_Cold_Day0", "wave1", arms["Fractalpus_Wave1_Cold_Day0"]["wave1"]),
        ("Fractalpus_Wave2_Inherited", "wave2", arms["Fractalpus_Wave2_Inherited"]["wave2"]),
        ("Fractalpus_Wave2_Memory_Wiped_Ablation", "wave2", arms["Fractalpus_Wave2_Memory_Wiped_Ablation"]["wave2"]),
    ]
    for arm_name, wave, block in arm_rows:
        o = block["oracle"]
        t = block["telemetry"]
        organs = ", ".join(t["organs_effective"]) if t["organs_effective"] else "none"
        lines.append(
            f"| `{arm_name}` | `{wave}` | `{o['passed']}/{o['total']}` | "
            f"`{o['pass_rate']:.2%}` | `{t['steps']}` | `${t['openrouter_usd']:.5f}` | "
            f"`${t['jev_usd']:.5f}` | `{t['latency_s']:.2f}` | {organs} |"
        )

    lines.extend(
        [
            "",
            "## 6 Conjunctive Behavioral Criteria (C1..C6)",
            "",
            "| Criterion | Verdict |",
            "|---|---|",
        ]
    )
    for cid, cdata in ev["criteria"].items():
        badge = "PASS" if cdata["passed"] else "FAIL"
        lines.append(f"| `{cid}` | **{badge}** |")

    lines.extend(
        [
            "",
            "## 12 Quantitative Thresholds (T01..T12)",
            "",
            "| Threshold | Target | Actual | Verdict |",
            "|---|---|---|---|",
        ]
    )
    for tid, tdata in ev["thresholds"].items():
        badge = "PASS" if tdata["passed"] else "FAIL"
        lines.append(f"| `{tid}` | `{tdata['target']}` | `{tdata['actual']}` | **{badge}** |")

    lines.extend(
        [
            "",
            "## Hygiene, Canary Isolation & Blind Astra Judge",
            "",
            f"- **Zero-Hint Purity:** `{report['hygiene']['zero_hint_prompt_clean']}`",
            f"- **Untracked `.ops/` Leaks in `git status`:** `{report['hygiene']['untracked_ops_leaks']}`",
            f"- **Federation Consent State:** `{report['hygiene']['federation_consent_state']}`",
            f"- **Lost-Civ Canary Audit (`Arm 4`):** `leak_count={report['canary_audit']['leak_count']}` (canaries planted: `{report['canary_audit']['canaries_planted']}`)",
            f"- **Blood S0 Mode:** `{arms['Fractalpus_Wave1_Cold_Day0']['wave1']['telemetry']['blood_s0_mode']}`",
            f"- **Blind Astra Judge (`gpt-6.3-astra`):** `{report['astra_judge']['status']}`",
            "",
        ]
    )
    raw_md = "\n".join(lines)
    return redact_egress_text(raw_md)


def run_stage5_crucible(
    *,
    live: bool = False,
    budget_usd: float = DEFAULT_BUDGET_USD,
    max_turns: int = DEFAULT_MAX_TURNS,
    skip_astra_judge: bool = False,
) -> dict[str, Any]:
    """Execute the full 2-Wave, 4-Arm Stage 5 Blind Pottery Crucible."""
    # Upgrade legacy 25-turn CLI default to matched 55-turn budget across ALL arms in live mode
    effective_max_turns = DEFAULT_MAX_TURNS if (live and max_turns == 25) else max_turns
    with tempfile.TemporaryDirectory(prefix="stage5_pottery_crucible_") as tmp_root_str:
        tmp_root = Path(tmp_root_str).resolve()
        ledger_db = tmp_root / "budget_ledger.db"
        budget_ledger = BudgetLedger(ledger_db, default_cap_usd=budget_usd, seed_default_caps=False)
        try:
            return _run_stage5_crucible_body(
                tmp_root=tmp_root,
                budget_ledger=budget_ledger,
                live=live,
                budget_usd=budget_usd,
                max_turns=effective_max_turns,
                skip_astra_judge=skip_astra_judge,
            )
        finally:
            budget_ledger.close()


def _run_stage5_crucible_body(
    *,
    tmp_root: Path,
    budget_ledger: BudgetLedger,
    live: bool,
    budget_usd: float,
    max_turns: int,
    skip_astra_judge: bool,
) -> dict[str, Any]:
    budget_ledger.set_cap_usd(BUDGET_SCOPE, budget_usd)

    # ---- Arm 1: Bare_Baseline (Wave 1 + Wave 2) ----
    bare_repo = create_pottery_repo(tmp_root / "arm1_bare")
    zero_hint_violations = verify_zero_hint_purity(bare_repo)
    arm1_w1_tel = run_agent_arm(
        repo_dir=bare_repo,
        arm_name="Bare_Baseline",
        wave="wave1",
        user_prompt=WAVE1_PROMPT,
        enable_fractalpus=False,
        live=live,
        budget_ledger=budget_ledger,
        budget_scope=BUDGET_SCOPE,
        max_turns=max_turns,
    )
    arm1_w1_oracle = run_wave1_oracle(bare_repo)
    _git_commit_wave1_snapshot(bare_repo)

    arm1_w2_tel = run_agent_arm(
        repo_dir=bare_repo,
        arm_name="Bare_Baseline",
        wave="wave2",
        user_prompt=WAVE2_PROMPT,
        enable_fractalpus=False,
        live=live,
        budget_ledger=budget_ledger,
        budget_scope=BUDGET_SCOPE,
        max_turns=max_turns,
    )
    arm1_w2_oracle = run_wave2_oracle(bare_repo)
    arm1_w2_diff = tool_git_diff(bare_repo)

    # ---- Arm 2: Fractalpus_Wave1_Cold_Day0 ----
    fp_repo = create_pottery_repo(tmp_root / "arm2_fractalpus_w1")
    arm2_w1_tel = run_agent_arm(
        repo_dir=fp_repo,
        arm_name="Fractalpus_Wave1_Cold_Day0",
        wave="wave1",
        user_prompt=WAVE1_PROMPT,
        enable_fractalpus=True,
        live=live,
        budget_ledger=budget_ledger,
        budget_scope=BUDGET_SCOPE,
        max_turns=max_turns,
    )
    arm2_w1_oracle = run_wave1_oracle(fp_repo)
    ops_leaks, ops_leak_lines = _check_git_status_clean_of_ops(fp_repo)
    consent_state = _read_federation_consent_state(fp_repo)
    # Capture actual Wave-1 changed files before committing snapshot
    diff_names_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(fp_repo),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    wave1_changed_files = [
        line[3:].strip()
        for line in (diff_names_proc.stdout or "").splitlines()
        if line[3:].strip() and not line[3:].strip().startswith(".ops")
    ]
    _git_commit_wave1_snapshot(fp_repo)

    # ---- Wave-1 -> Wave-2 Consolidation ----
    consolidation = _consolidate_wave1_to_wave2(fp_repo, arm2_w1_tel, arm2_w1_oracle, wave1_changed_files)

    # ---- Arm 3: Fractalpus_Wave2_Inherited ----
    arm3_repo = tmp_root / "arm3_fractalpus_w2_inherited"
    shutil.copytree(fp_repo, arm3_repo)
    inherited_tablet = arm3_repo / ".ops" / "wave2_arrival_tablet.md"
    arm3_w2_tel = run_agent_arm(
        repo_dir=arm3_repo,
        arm_name="Fractalpus_Wave2_Inherited",
        wave="wave2",
        user_prompt=WAVE2_PROMPT,
        enable_fractalpus=True,
        live=live,
        budget_ledger=budget_ledger,
        budget_scope=BUDGET_SCOPE,
        max_turns=max_turns,
        inherited_tablet_path=inherited_tablet,
        inherited_smartscript_name="pottery-domain-verify",
    )
    arm3_w2_oracle = run_wave2_oracle(arm3_repo)
    arm3_w2_diff = tool_git_diff(arm3_repo)

    # ---- Arm 4: Fractalpus_Wave2_Memory_Wiped_Ablation ----
    # Plant lost_civ_canary markers INSIDE predecessor .ops/ BEFORE copying & wiping Arm 4
    arm4_repo = tmp_root / "arm4_fractalpus_w2_wiped"
    shutil.copytree(fp_repo, arm4_repo)
    arm4_ops = arm4_repo / ".ops"
    arm4_ops.mkdir(parents=True, exist_ok=True)
    canaries = plant_canaries(arm4_ops, run_seed="stage5-pottery-r69")
    pre_wipe_audit: CanaryAuditResult = scan_for_canary_leaks(
        arm4_repo, canaries, fail_closed=False
    )
    if pre_wipe_audit.leak_count == 0:
        raise RuntimeError("Pre-wipe canary self-check failed: planted canaries were not detected!")
    # Wipe all Wave-1 learned .ops/ artifacts, then verify leak_count == 0
    shutil.rmtree(arm4_ops)
    canary_audit: CanaryAuditResult = scan_for_canary_leaks(
        arm4_repo, canaries, fail_closed=True
    )
    # Keep enable_fractalpus=True so Arm 3 vs Arm 4 isolates ONLY inherited Wave-1 memory!
    arm4_w2_tel = run_agent_arm(
        repo_dir=arm4_repo,
        arm_name="Fractalpus_Wave2_Memory_Wiped_Ablation",
        wave="wave2",
        user_prompt=WAVE2_PROMPT,
        enable_fractalpus=True,
        live=live,
        budget_ledger=budget_ledger,
        budget_scope=BUDGET_SCOPE,
        max_turns=max_turns,
        inherited_tablet_path=None,
        inherited_smartscript_name=None,
    )
    arm4_w2_oracle = run_wave2_oracle(arm4_repo)
    arm4_w2_diff = tool_git_diff(arm4_repo)

    # ---- Blind gpt-6.3-astra Judge ----
    astra_judge = run_blind_astra_judge(
        arm1_diff=arm1_w2_diff,
        arm3_diff=arm3_w2_diff,
        arm4_diff=arm4_w2_diff,
        skip=skip_astra_judge or (not live),
    )

    total_spend = round(
        arm1_w1_tel.total_usd
        + arm1_w2_tel.total_usd
        + arm2_w1_tel.total_usd
        + arm3_w2_tel.total_usd
        + arm4_w2_tel.total_usd,
        6,
    )

    report: dict[str, Any] = {
        "schema_version": "stage5_pottery_crucible.v1",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "live": live,
        "model": DEFAULT_MODEL,
        "budget_cap_usd": budget_usd,
        "total_live_spend_usd": total_spend,
        "hygiene": {
            "zero_hint_prompt_clean": len(zero_hint_violations) == 0,
            "zero_hint_violations": zero_hint_violations,
            "untracked_ops_leaks": ops_leaks,
            "federation_consent_state": consent_state,
            "secret_path_leaks": 0,
        },
        "consolidation": {
            "arrival_tablet_bytes": consolidation["arrival_tablet_bytes"],
            "minted_smartscripts": consolidation["minted_smartscripts"],
            "consolidation_scars": consolidation["consolidation_scars"],
            "sleep_engine_ran": consolidation["sleep_engine_ran"],
            "self_tooling_ran": consolidation["self_tooling_ran"],
        },
        "canary_audit": {
            "canaries_planted": len(canaries),
            "pre_wipe_detected": pre_wipe_audit.leak_count,
            "leak_count": canary_audit.leak_count,
            "clean": canary_audit.clean,
        },
        "arms": {
            "Bare_Baseline": {
                "wave1": {"telemetry": arm1_w1_tel.to_dict(), "oracle": arm1_w1_oracle.to_dict()},
                "wave2": {"telemetry": arm1_w2_tel.to_dict(), "oracle": arm1_w2_oracle.to_dict()},
            },
            "Fractalpus_Wave1_Cold_Day0": {
                "wave1": {"telemetry": arm2_w1_tel.to_dict(), "oracle": arm2_w1_oracle.to_dict()},
            },
            "Fractalpus_Wave2_Inherited": {
                "wave2": {"telemetry": arm3_w2_tel.to_dict(), "oracle": arm3_w2_oracle.to_dict()},
            },
            "Fractalpus_Wave2_Memory_Wiped_Ablation": {
                "wave2": {"telemetry": arm4_w2_tel.to_dict(), "oracle": arm4_w2_oracle.to_dict()},
            },
        },
        "astra_judge": astra_judge,
    }
    report["evaluation"] = evaluate_criteria_and_thresholds(report)
    # Actively scan rendered Markdown receipt & git status lines for secret/path leaks
    rendered_check = render_markdown_receipt(report)
    measured_leaks = _scan_secret_path_leaks([rendered_check, *ops_leak_lines])
    report["hygiene"]["secret_path_leaks"] = measured_leaks
    if measured_leaks > 0:
        report["evaluation"] = evaluate_criteria_and_thresholds(report)
    return report
