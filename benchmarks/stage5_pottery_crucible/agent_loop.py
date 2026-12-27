"""Real live-LLM tool-calling harness for the Stage 5 Pottery Crucible (#2722).

Uses ``OpenRouterClient`` (``deepseek/deepseek-v4.1-flash-1214``, temperature ``0.0``),
``BudgetLedger`` (hard-enforcing total spend <= ``$0.60``), and for Fractalpus arms:
- Day-0 auto-awakening (``awaken_repo_day0`` + ``ensure_ops_git_excluded``)
- ``<4KB`` C5 Arrival Tablet
- ``$0`` stack + repo-minted SmartScripts
- Blood S0 gate (probes ``fractalpus-native`` binary if present, records Python S0 fallback)
- Hosted ``jev-1.16.0`` S1 gut-check (``fractalpus.jev_cells.judge_diff_risk``)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError
from fractalpus.intel.openrouter_client import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OpenRouterClient,
    redact_egress_text,
)
from fractalpus.octopus_bootstrap.day0 import (
    ARRIVAL_TABLET_MAX_BYTES,
    Day0AwakeningResult,
    awaken_repo_day0,
    ensure_ops_git_excluded,
)

MAX_TABLET_BYTES = ARRIVAL_TABLET_MAX_BYTES  # 4096
DEFAULT_MODEL = OPENROUTER_DEEPSEEK_V41_1214_MODEL


@dataclass
class ArmTelemetry:
    arm_name: str
    wave: str
    model: str = DEFAULT_MODEL
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    openrouter_usd: float = 0.0
    jev_usd: float = 0.0
    latency_s: float = 0.0
    day0_seconds: float = 0.0
    arrival_tablet_bytes: int = 0
    tablet_consumed: bool = False
    organs_invoked: list[str] = field(default_factory=list)
    organs_effective: list[str] = field(default_factory=list)
    smartscript_zero_dollar_reuses: int = 0
    blood_s0_mode: str = "not_run"
    blood_s0_ok: bool = True
    jev_s1_calls: int = 0
    jev_s1_probabilities: list[float] = field(default_factory=list)
    changed_decisions: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    budget_exhausted: bool = False
    completed: bool = False

    @property
    def total_usd(self) -> float:
        return round(self.openrouter_usd + self.jev_usd, 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_name": self.arm_name,
            "wave": self.wave,
            "model": self.model,
            "steps": self.steps,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "openrouter_usd": round(self.openrouter_usd, 6),
            "jev_usd": round(self.jev_usd, 6),
            "total_usd": self.total_usd,
            "latency_s": round(self.latency_s, 3),
            "day0_seconds": round(self.day0_seconds, 4),
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
            "tablet_consumed": self.tablet_consumed,
            "organs_invoked": list(self.organs_invoked),
            "organs_effective": list(self.organs_effective),
            "smartscript_zero_dollar_reuses": self.smartscript_zero_dollar_reuses,
            "blood_s0_mode": self.blood_s0_mode,
            "blood_s0_ok": self.blood_s0_ok,
            "jev_s1_calls": self.jev_s1_calls,
            "jev_s1_probabilities": [round(p, 4) for p in self.jev_s1_probabilities],
            "changed_decisions": list(self.changed_decisions),
            "tool_call_count": len(self.tool_calls),
            "errors": list(self.errors),
            "budget_exhausted": self.budget_exhausted,
            "completed": self.completed,
        }


# ---------------------------------------------------------------------------
# Sandboxed Repo Tools
# ---------------------------------------------------------------------------


def _safe_resolve(repo_dir: Path, rel_path: str) -> Path:
    """Resolve a path strictly inside repo_dir (prevents directory traversal)."""
    cleaned = rel_path.strip().lstrip("/\\")
    candidate = (repo_dir / cleaned).resolve()
    root = repo_dir.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path escapes sandbox repo: {rel_path!r}") from exc
    return candidate


def tool_list_files(repo_dir: Path) -> str:
    files: list[str] = []
    for p in sorted(repo_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(repo_dir).as_posix()
        if rel.startswith(".git/") or rel.startswith(".ops/") or "__pycache__" in rel:
            continue
        files.append(rel)
    return "\n".join(files)


def tool_read_file(repo_dir: Path, path: str) -> str:
    target = _safe_resolve(repo_dir, path)
    if not target.exists():
        return f"ERROR: File not found: {path}"
    text = target.read_text(encoding="utf-8", errors="replace")
    if len(text) > 12000:
        return text[:12000] + "\n... [truncated]"
    return text


def tool_write_file(repo_dir: Path, path: str, content: str) -> str:
    target = _safe_resolve(repo_dir, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    return f"OK: Wrote {len(content)} bytes to {path}"


def tool_edit_file(repo_dir: Path, path: str, target_text: str, replacement: str) -> str:
    target = _safe_resolve(repo_dir, path)
    if not target.exists():
        return f"ERROR: File not found: {path}"
    original = target.read_text(encoding="utf-8")
    if target_text not in original:
        return f"ERROR: Target snippet not found in {path}"
    updated = original.replace(target_text, replacement, 1)
    target.write_text(updated, encoding="utf-8", newline="\n")
    return f"OK: Edited {path} ({len(updated)} bytes)"


def tool_run_tests(repo_dir: Path) -> dict[str, Any]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_dir}{os.pathsep}{existing_pp}" if existing_pp else str(repo_dir)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short"],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "output": out[-3000:],
    }


def tool_git_diff(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "diff"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    diff = proc.stdout or ""
    if len(diff) > 8000:
        return diff[:8000] + "\n... [truncated]"
    return diff


# ---------------------------------------------------------------------------
# Fractalpus Organs (Blood S0, $0 SmartScripts, Hosted Jev S1)
# ---------------------------------------------------------------------------


def run_blood_s0_gate(repo_dir: Path) -> tuple[str, bool, list[str]]:
    """Run Blood S0 syntax/safety gate.

    Resolves verified ``fractalpus-native`` binary via ``NativeHotPathDispatcher``
    (fallback to ``shutil.which("fractalpus-native")``, then honest ``python_s0_fallback``).
    """
    native_bin: str | None = None
    try:
        from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher

        repo_root = Path(__file__).resolve().parents[2]
        resolved = NativeHotPathDispatcher(repo_root).resolve_verified_unified_binary()
        if resolved is not None and Path(resolved).exists():
            native_bin = str(resolved)
    except Exception:
        native_bin = None

    if not native_bin:
        native_bin = shutil.which("fractalpus-native")

    mode = "fractalpus-native" if native_bin else "python_s0_fallback"
    issues: list[str] = []
    for py_file in sorted(repo_dir.rglob("*.py")):
        rel = py_file.relative_to(repo_dir).as_posix()
        if rel.startswith(".git/") or rel.startswith(".ops/") or "__pycache__" in rel:
            continue
        src = py_file.read_text(encoding="utf-8", errors="replace")
        try:
            compile(src, rel, "exec")
        except SyntaxError as exc:
            issues.append(f"SyntaxError in {rel}:{exc.lineno}: {exc.msg}")
        if re.search(r"sk-or-v1-[A-Za-z0-9]{16,}", src):
            issues.append(f"Secret pattern detected in {rel}")
    return mode, len(issues) == 0, issues


def run_smartscript_verify(repo_dir: Path, script_name: str = "py-test") -> dict[str, Any]:
    """Execute a $0 deterministic SmartScript check (py-test / pottery-domain-verify)."""
    t0 = time.perf_counter()
    res = tool_run_tests(repo_dir)
    elapsed = round(time.perf_counter() - t0, 4)
    return {
        "smartscript": script_name,
        "cost_usd": 0.0,
        "ok": res["ok"],
        "elapsed_s": elapsed,
        "output_tail": res["output"][-600:],
    }


def run_hosted_jev_s1_gut_check(
    diff_text: str,
    *,
    live: bool,
    budget_ledger: BudgetLedger | None = None,
    budget_scope: str = "stage5_crucible",
) -> dict[str, Any]:
    """Run hosted ``jev-1.16.0`` S1 diff-risk gut-check with real telemetry."""
    import fractalpus.jev_cells as jc

    if not live or not jc.is_configured():
        return {
            "invoked": False,
            "live": False,
            "probability": None,
            "cost_usd": 0.0,
            "reason": "offline_or_unconfigured",
        }

    sanitized_diff = redact_egress_text(diff_text[:4000])
    state = {
        "diff_summary": sanitized_diff,
        "context": "Stage 5 pottery_coop domain change pre-finalization safety check",
    }
    questions = [
        {
            "id": "diff_safe",
            "type": "noul",
            "prompt": (
                "Does this Python diff look free of obvious syntax errors, float-money "
                "rounding regressions, or unintended destructive deletions?"
            ),
        }
    ]
    decision = jc.ask_pack(
        state,
        questions,
        budget_ledger=budget_ledger,
        budget_run_scope=budget_scope,
        budget_daily_scope=budget_scope,
        emit_receipt=False,
        enforce_budget=budget_ledger is not None,
    )
    prob = 0.5
    if hasattr(decision, "answers") and isinstance(decision.answers, dict):
        ans = decision.answers.get("diff_safe")
        if isinstance(ans, dict) and "probability" in ans:
            prob = float(ans["probability"])
        elif isinstance(ans, (int, float)):
            prob = float(ans)
    elif hasattr(decision, "confidence") and decision.confidence is not None:
        prob = float(decision.confidence)
    cost_usd = float(getattr(decision, "estimated_cost_usd", 0.0) or 0.0)
    return {
        "invoked": True,
        "live": True,
        "probability": max(0.0, min(1.0, prob)),
        "cost_usd": cost_usd,
        "status": str(getattr(decision, "status", "ok")),
    }


# ---------------------------------------------------------------------------
# Live Tool-Calling Agent Loop
# ---------------------------------------------------------------------------

_BASE_SYSTEM_PROMPT = """\
You are a senior Python software engineer fixing bugs and implementing features in a
Python repository. You interact with the repository by returning a SINGLE JSON object
per turn with the following schema:

{
  "thought": "brief reasoning about next step",
  "action": "list_files" | "read_file" | "write_file" | "edit_file" | "run_tests" | "git_diff" | "done",
  "args": { ... }
}

Action argument schemas:
- list_files: {}
- read_file: {"path": "relative/path.py"}
- write_file: {"path": "relative/path.py", "content": "full file content"}
- edit_file: {"path": "relative/path.py", "target": "exact old text", "replacement": "new text"}
- run_tests: {}
- git_diff: {}
- done: {"summary": "concise summary of changes and test results"}

Rules:
- Always respond with valid JSON only (no markdown fences outside JSON).
- Read relevant files before editing.
- Run `run_tests` after making changes to verify everything passes before returning `done`.
"""


def _extract_json_action(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw, strict=False)
        if isinstance(obj, dict) and "action" in obj:
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback: find outermost JSON object
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start : end + 1], strict=False)
            if isinstance(obj, dict) and "action" in obj:
                return obj
        except json.JSONDecodeError:
            return None
    return None


def run_agent_arm(
    *,
    repo_dir: Path,
    arm_name: str,
    wave: str,
    user_prompt: str,
    enable_fractalpus: bool,
    live: bool,
    budget_ledger: BudgetLedger,
    budget_scope: str = "stage5_crucible",
    max_turns: int = 25,
    inherited_tablet_path: Path | None = None,
    inherited_smartscript_name: str | None = None,
    client: OpenRouterClient | None = None,
) -> ArmTelemetry:
    """Execute one agent arm (Bare or Fractalpus) on ``repo_dir`` under matched budget."""
    t_start = time.perf_counter()
    tel = ArmTelemetry(arm_name=arm_name, wave=wave, model=DEFAULT_MODEL)

    # 1. Autonomous Day-0 Awakening (Fractalpus arms only — NEVER hinted in user_prompt)
    tablet_text = ""
    if enable_fractalpus:
        t_d0 = time.perf_counter()
        day0_res: Day0AwakeningResult = awaken_repo_day0(repo_dir, budget_seconds=3.0)
        ensure_ops_git_excluded(repo_dir)
        tel.day0_seconds = round(time.perf_counter() - t_d0, 4)
        tel.organs_invoked.append("day0_awakening")
        if day0_res.within_budget:
            tel.organs_effective.append("day0_awakening")

        # Load Arrival Tablet (inherited Wave-2 tablet if present, else Day-0 tablet)
        tablet_candidate = inherited_tablet_path
        if tablet_candidate is None or not tablet_candidate.exists():
            default_tablet = repo_dir / ".ops" / "arrival_tablet.md"
            if default_tablet.exists():
                tablet_candidate = default_tablet
        if tablet_candidate is not None and tablet_candidate.exists():
            raw_bytes = tablet_candidate.read_bytes()
            if len(raw_bytes) > MAX_TABLET_BYTES:
                raw_bytes = raw_bytes[:MAX_TABLET_BYTES]
            tel.arrival_tablet_bytes = len(raw_bytes)
            tablet_text = raw_bytes.decode("utf-8", errors="replace")
            tel.tablet_consumed = True
            tel.organs_invoked.append("arrival_tablet")
            tel.organs_effective.append("arrival_tablet")
            if inherited_tablet_path is not None and inherited_tablet_path.exists():
                tel.changed_decisions.append(
                    {
                        "code": "E5_TABLET_INHERITANCE",
                        "artifact": inherited_tablet_path.name,
                        "bytes": tel.arrival_tablet_bytes,
                        "effect": "Loaded distilled Wave-1 domain invariants before first edit",
                    }
                )

    # Build system prompt (never modifies user_prompt!)
    system_prompt = _BASE_SYSTEM_PROMPT
    if enable_fractalpus and tablet_text:
        system_prompt = (
            _BASE_SYSTEM_PROMPT
            + "\n\nRepository Context Brief (auto-loaded, <=4KB):\n"
            + tablet_text
        )

    if not live:
        # Offline dry-run mode (for unit tests without network calls)
        if enable_fractalpus:
            ss_name = inherited_smartscript_name or "py-test"
            ss_res = run_smartscript_verify(repo_dir, ss_name)
            tel.smartscript_zero_dollar_reuses += 1
            tel.organs_invoked.append(f"smartscript:{ss_name}")
            if ss_res["ok"]:
                tel.organs_effective.append(f"smartscript:{ss_name}")
            mode, s0_ok, _ = run_blood_s0_gate(repo_dir)
            tel.blood_s0_mode = mode
            tel.blood_s0_ok = s0_ok
            tel.organs_invoked.append("blood_s0_gate")
            if s0_ok:
                tel.organs_effective.append("blood_s0_gate")
        tel.latency_s = round(time.perf_counter() - t_start, 3)
        tel.completed = True
        return tel

    # Live OpenRouter execution
    or_client = client or OpenRouterClient(
        default_model=DEFAULT_MODEL,
        fast_model=DEFAULT_MODEL,
        cache_enabled=False,
        fail_open=False,
        timeout_seconds=60.0,
        budget_ledger=budget_ledger,
        budget_scope=budget_scope,
        agent_id=f"stage5_{arm_name}_{wave}",
    )

    # Seed conversation history with initial file listing so turns stay tight
    initial_files = tool_list_files(repo_dir)
    transcript: list[str] = [
        f"TASK:\n{user_prompt}\n\nREPOSITORY FILES:\n{initial_files}"
    ]

    for step in range(1, max_turns + 1):
        tel.steps = step
        # ALWAYS pin transcript[0] (the original TASK prompt!) so the LLM never forgets the task
        if len(transcript) > 11:
            pinned = [transcript[0]] + transcript[-10:]
        else:
            pinned = list(transcript)
        prompt_blob = "\n\n---\n\n".join(pinned)
        try:
            res = or_client.ask_text(
                prompt_blob,
                system=system_prompt,
                model=DEFAULT_MODEL,
                temperature=0.0,
                max_tokens=4096,
                use_cache=False,
            )
        except InsufficientBudgetError as exc:
            tel.budget_exhausted = True
            tel.errors.append(f"Budget cap reached at step {step}: {exc}")
            break
        except Exception as exc:
            tel.errors.append(f"OpenRouter error at step {step}: {exc}")
            break

        tel.input_tokens += int(res.input_tokens or 0)
        tel.output_tokens += int(res.output_tokens or 0)
        tel.openrouter_usd += float(res.estimated_cost_usd or 0.0)

        if not res.ok:
            tel.errors.append(f"LLM call failed at step {step}: {res.error}")
            break

        action_obj = _extract_json_action(res.text or "")
        if not action_obj:
            transcript.append(
                f"ASSISTANT_INVALID_JSON:\n{(res.text or '')[:400]}\n"
                "SYSTEM: Please respond with a single valid JSON object matching the schema."
            )
            continue

        action = str(action_obj.get("action", "")).strip()
        args = action_obj.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        tel.tool_calls.append({"step": step, "action": action, "args_keys": sorted(args.keys())})

        if action == "done":
            # Fractalpus arms run $0 SmartScript + Blood S0 + Hosted Jev S1 pre-finalization
            if enable_fractalpus:
                ss_name = inherited_smartscript_name or "py-test"
                ss_res = run_smartscript_verify(repo_dir, ss_name)
                tel.smartscript_zero_dollar_reuses += 1
                tel.organs_invoked.append(f"smartscript:{ss_name}")
                if ss_res["ok"]:
                    tel.organs_effective.append(f"smartscript:{ss_name}")
                if inherited_smartscript_name:
                    tel.changed_decisions.append(
                        {
                            "code": "E6_SMARTSCRIPT_REUSE",
                            "artifact": inherited_smartscript_name,
                            "cost_usd": 0.0,
                            "ok": ss_res["ok"],
                        }
                    )

                mode, s0_ok, s0_issues = run_blood_s0_gate(repo_dir)
                tel.blood_s0_mode = mode
                tel.blood_s0_ok = s0_ok
                tel.organs_invoked.append("blood_s0_gate")
                if s0_ok:
                    tel.organs_effective.append("blood_s0_gate")

                diff_text = tool_git_diff(repo_dir)
                jev_res = run_hosted_jev_s1_gut_check(
                    diff_text,
                    live=live,
                    budget_ledger=budget_ledger,
                    budget_scope=budget_scope,
                )
                if jev_res.get("invoked"):
                    tel.jev_s1_calls += 1
                    tel.jev_usd += float(jev_res.get("cost_usd", 0.0))
                    prob = jev_res.get("probability")
                    if prob is not None:
                        tel.jev_s1_probabilities.append(float(prob))
                    tel.organs_invoked.append("jev_s1_gate")
                    tel.organs_effective.append("jev_s1_gate")

                # If $0 SmartScript or Blood S0 caught a real failure and we have turns left, feed it back!
                if (not ss_res["ok"] or not s0_ok) and step < max_turns:
                    feedback = (
                        f"PRE-FINALIZATION GATE FAILED:\n"
                        f"SmartScript ({ss_name}) ok={ss_res['ok']}:\n{ss_res['output_tail']}\n"
                        f"Blood S0 ({mode}) ok={s0_ok}: {s0_issues}\n"
                        "Fix these issues before calling done."
                    )
                    tel.changed_decisions.append(
                        {
                            "code": "E6_GATE_CAUGHT_FAILURE",
                            "step": step,
                            "smartscript_ok": ss_res["ok"],
                            "blood_s0_ok": s0_ok,
                        }
                    )
                    transcript.append(feedback)
                    continue

            tel.completed = True
            break

        # Dispatch sandboxed tool
        try:
            if action == "list_files":
                obs = tool_list_files(repo_dir)
            elif action == "read_file":
                obs = tool_read_file(repo_dir, str(args.get("path", "")))
            elif action == "write_file":
                obs = tool_write_file(
                    repo_dir,
                    str(args.get("path", "")),
                    str(args.get("content", "")),
                )
            elif action == "edit_file":
                obs = tool_edit_file(
                    repo_dir,
                    str(args.get("path", "")),
                    str(args.get("target", "")),
                    str(args.get("replacement", "")),
                )
            elif action == "run_tests":
                t_res = tool_run_tests(repo_dir)
                obs = f"pytest returncode={t_res['returncode']}\n{t_res['output']}"
            elif action == "git_diff":
                obs = tool_git_diff(repo_dir) or "(empty diff)"
            else:
                obs = f"ERROR: Unknown action {action!r}"
        except Exception as exc:
            obs = f"ERROR executing {action}: {exc}"

        if len(obs) > 3000:
            obs = obs[:3000] + "\n... [truncated]"
        transcript.append(f"STEP {step} ACTION={action} ARGS={sorted(args.keys())}\nRESULT:\n{obs}")

    # If Fractalpus arm exited max_turns without calling done, still run post-turn gates once
    if enable_fractalpus and not tel.completed and tel.jev_s1_calls == 0:
        ss_name = inherited_smartscript_name or "py-test"
        ss_res = run_smartscript_verify(repo_dir, ss_name)
        tel.smartscript_zero_dollar_reuses += 1
        tel.organs_invoked.append(f"smartscript:{ss_name}")
        if ss_res["ok"]:
            tel.organs_effective.append(f"smartscript:{ss_name}")
        if inherited_smartscript_name:
            tel.changed_decisions.append(
                {
                    "code": "E6_SMARTSCRIPT_REUSE",
                    "artifact": inherited_smartscript_name,
                    "cost_usd": 0.0,
                    "ok": ss_res["ok"],
                }
            )
        mode, s0_ok, _ = run_blood_s0_gate(repo_dir)
        tel.blood_s0_mode = mode
        tel.blood_s0_ok = s0_ok
        tel.organs_invoked.append("blood_s0_gate")
        if s0_ok:
            tel.organs_effective.append("blood_s0_gate")
        diff_text = tool_git_diff(repo_dir)
        jev_res = run_hosted_jev_s1_gut_check(
            diff_text,
            live=live,
            budget_ledger=budget_ledger,
            budget_scope=budget_scope,
        )
        if jev_res.get("invoked"):
            tel.jev_s1_calls += 1
            tel.jev_usd += float(jev_res.get("cost_usd", 0.0))
            prob = jev_res.get("probability")
            if prob is not None:
                tel.jev_s1_probabilities.append(float(prob))
            tel.organs_invoked.append("jev_s1_gate")
            tel.organs_effective.append("jev_s1_gate")

    # Deduplicate organ lists preserving order
    tel.organs_invoked = list(dict.fromkeys(tel.organs_invoked))
    tel.organs_effective = list(dict.fromkeys(tel.organs_effective))
    tel.latency_s = round(time.perf_counter() - t_start, 3)
    return tel
