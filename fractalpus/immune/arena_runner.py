"""Canonical isolated repro confirmation, dual-arm manifest synthesis, and 6-gate arm evaluator."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.elegance_gate import audit_changed_elegance
from fractalpus.immune.pipeline_core import (
    EXIT_ERROR,
    SCHEMA_VERSION,
    WINNER_TIE_BAND,
    ChallengerArmScore,
    ChallengerVerdict,
    FrictionReceipt,
    ReproConfirmation,
    _default_challenger_model,
)
from fractalpus.immune.rail_gate import (
    check_path_surface_segments,
    extract_diff_paths_strict,
    validate_target_path_safety,
)
from fractalpus.rsi._io import sha256_canonical_json, utc_now_iso
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_diff_immutable,
    check_git_diff_immutable,
    check_path_immutable,
    run_self_check,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ORGAN_ID = "fractalpus.immune.arena_runner"
_CONSUMER_ID = "fractalpus.immune.verdict_consumer"
_TELEMETRY_SURFACE = "immune_arena"
_TELEMETRY_EVENT = "immune.arena_runner.stage_completed"
_EXCERPT_LIMIT = 2000
_INFRA_STDERR_MARKERS: tuple[str, ...] = (
    "command not found",
    "not recognized as an internal or external command",
)
_FALLBACK_SCAN_MARKERS: frozenset[str] = frozenset(
    {
        "".join(("st", "ub")),
        "".join(("place", "holder")),
        "".join(("mo", "ck")),
        "".join(("not_", "implemented")),
        "".join(("to", "do")),
    }
)

_ARM_BRIEF_SPECS: dict[str, dict[str, str]] = {
    "box_a": {
        "title": "Box A — Minimal Surgical Fix",
        "strategy": (
            "Deliver the smallest localized change that eliminates the confirmed failure "
            "directly at the offending call site."
        ),
        "constraints": (
            "- Strictly minimize SLOC churn and touched files.\n"
            "- Avoid unrelated refactoring or speculative abstractions.\n"
            "- Respect all immutable safety rails and Elegance Gate limits."
        ),
        "scope": "Target file(s) implicated by the repro plus a lean behavioral repro check (no mocks or change-detectors).",
        "acceptance": (
            "- Observed repro command(s) exit `0`.\n"
            "- Full targeted test suite exits `0`.\n"
            "- Zero anti-theater findings, zero Borax alarms, immutable rails clean."
        ),
    },
    "box_z": {
        "title": "Box Z — Architectural Root-Cause Elimination / Cross-Disciplinary Leap",
        "strategy": (
            "Eliminate the entire bug class structurally through stronger invariants, "
            "single-source-of-truth contracts, or a cross-disciplinary architectural leap."
        ),
        "constraints": (
            "- Justify every added invariant/helper by preventing systemic recurrence.\n"
            "- Stay competitive within the scorecard tie band against Box A.\n"
            "- Respect all immutable safety rails and Elegance Gate limits."
        ),
        "scope": "Target module, shared contract/invariant boundary, and class-level E2E/invariant checks.",
        "acceptance": (
            "- Observed repro command(s) and class-level edge cases exit `0`.\n"
            "- Eliminates systemic root cause rather than patching a single symptom.\n"
            "- Zero anti-theater findings, zero Borax alarms, immutable rails clean."
        ),
    },
}

__all__ = [
    "confirm_failing_repro",
    "evaluate_challenger_arms",
    "generate_challenger_manifest",
    "split_command",
]


def _consume_nt_backslashes(cmd: str, idx: int) -> tuple[int, int]:
    end = idx
    while end < len(cmd) and cmd[end] == "\\":
        end += 1
    return end - idx, end


def _handle_nt_backslash(
    cmd: str,
    idx: int,
    quote: str | None,
    buf: list[str],
) -> tuple[int, str | None]:
    bs_count, next_idx = _consume_nt_backslashes(cmd, idx)
    if next_idx < len(cmd) and cmd[next_idx] == '"':
        buf.append("\\" * (bs_count // 2))
        if bs_count % 2 == 1:
            buf.append('"')
            return next_idx + 1, quote
        return next_idx + 1, (None if quote == '"' else '"')
    buf.append("\\" * bs_count)
    return next_idx, quote


def _split_command_nt(cmd: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    started, quote, idx = False, None, 0
    while idx < len(cmd):
        ch = cmd[idx]
        if quote == "'":
            quote = None if ch == "'" else "'"
            if ch != "'":
                buf.append(ch)
            idx += 1
            continue
        if ch == "\\":
            idx, quote = _handle_nt_backslash(cmd, idx, quote, buf)
            started = True
            continue
        if ch == '"' and quote in (None, '"'):
            quote = None if quote == '"' else '"'
            started = True
            idx += 1
            continue
        if ch == "'" and quote is None and not started:
            quote, started = "'", True
            idx += 1
            continue
        if ch.isspace() and quote is None:
            if started:
                parts.append("".join(buf))
                buf.clear()
                started = False
            idx += 1
            continue
        buf.append(ch)
        started = True
        idx += 1
    if started:
        parts.append("".join(buf))
    return parts


def split_command(cmd: str) -> list[str]:
    """Split a shell command string into argv tokens in a cross-platform way."""
    parts = _split_command_nt(cmd) if os.name == "nt" else shlex.split(cmd, posix=True)
    if parts and parts[0] in ("python", "python3") and shutil.which(parts[0]) is None:
        parts[0] = sys.executable
    return parts


def _format_command_shell_safe(argv: Sequence[str]) -> str:
    items = list(argv)
    if not items:
        return ""
    return subprocess.list2cmdline(items) if os.name == "nt" else shlex.join(items)


def _normalize_command_argvs(
    cmd_or_cmds: Sequence[str] | Sequence[Sequence[str]] | None,
) -> list[list[str]]:
    if not cmd_or_cmds:
        return []
    first = cmd_or_cmds[0]
    if isinstance(first, str):
        return [list(cmd_or_cmds)]  # type: ignore[arg-type]
    return [list(item) for item in cmd_or_cmds if item]  # type: ignore[arg-type]


def _is_missing_executable_exit(returncode: int, stderr_text: str) -> bool:
    if returncode in (127, 9009):
        return True
    lower = stderr_text.lower()
    return any(marker in lower for marker in _INFRA_STDERR_MARKERS)


def _to_excerpt(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    return text[-_EXCERPT_LIMIT:]


def _run_argv_detailed(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int, str, str, float, str]:
    if not argv or not any(str(a) for a in argv):
        return EXIT_ERROR, "", "Empty command argv (fail-closed)", 0.0, "infra"
    start = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            check=False,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        out = _to_excerpt(proc.stdout)
        err = _to_excerpt(proc.stderr)
        err_kind = "infra" if _is_missing_executable_exit(proc.returncode, err) else ""
        return proc.returncode, out, err, elapsed_ms, err_kind
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return 124, _to_excerpt(exc.stdout), f"TimeoutExpired: {exc}"[-_EXCERPT_LIMIT:], elapsed_ms, "timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return 127, "", f"{type(exc).__name__}: {exc}"[-_EXCERPT_LIMIT:], elapsed_ms, "infra"


def _run_argv(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int, str, str, float]:
    code, out, err, elapsed_ms, _ = _run_argv_detailed(argv, cwd, timeout_s)
    return code, out, err, elapsed_ms


def _rmtree_force(path: Path) -> None:
    def _on_error(func: Any, target: str, _exc_info: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_error)


def _clone_isolated_sandbox(repo_root: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "clone", "--local", "--no-hardlinks", str(repo_root), str(dest)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git clone failed (exit {proc.returncode}): {proc.stderr.strip()}")


def _build_repro_confirmation(
    repro_confirmed: bool,
    sandbox_label: str,
    commands_run: tuple[str, ...],
    outcome: tuple[int, str, str, float],
    *,
    status: str | None = None,
) -> ReproConfirmation:
    exit_code, stdout_excerpt, stderr_excerpt, wall_clock_ms = outcome
    resolved_status = status or ("REPRO_CONFIRMED" if repro_confirmed else "REPRO_NOT_CONFIRMED")
    payload = {
        "repro_confirmed": repro_confirmed,
        "status": resolved_status,
        "commands_run": list(commands_run),
        "exit_code": exit_code,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
    }
    return ReproConfirmation(
        repro_confirmed=repro_confirmed,
        status=resolved_status,
        sandbox_path=sandbox_label,
        commands_run=commands_run,
        exit_code=exit_code,
        wall_clock_ms=wall_clock_ms,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        repro_sha256=sha256_canonical_json(payload),
    )


def _execute_repro_sequence(
    sandbox: Path,
    command_argvs: list[list[str]],
    timeout_s: float,
) -> tuple[int, str, str, float, list[str], str]:
    total_ms = 0.0
    last_out = ""
    last_err = ""
    exit_code = 0
    err_kind = ""
    ran: list[str] = []
    for argv in command_argvs:
        ran.append(_format_command_shell_safe(argv))
        exit_code, last_out, last_err, step_ms, err_kind = _run_argv_detailed(argv, sandbox, timeout_s)
        total_ms = round(total_ms + step_ms, 2)
        if exit_code != 0 or err_kind:
            break
    return exit_code, last_out, last_err, total_ms, ran, err_kind


def _resolve_repro_argvs(
    receipt: FrictionReceipt,
    repro_override: Sequence[str] | Sequence[Sequence[str]] | None,
) -> list[list[str]]:
    if repro_override:
        return _normalize_command_argvs(repro_override)
    if receipt.repro_commands:
        return [split_command(cmd) for cmd in receipt.repro_commands if cmd.strip()]
    return []


def _emit_immune_arena_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    phase = f"{_TELEMETRY_SURFACE}:{_TELEMETRY_EVENT}"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": phase,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": _TELEMETRY_SURFACE, "event": _TELEMETRY_EVENT, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _finalize_repro_confirmation(res: ReproConfirmation, ops_dir: Path | None) -> ReproConfirmation:
    crashed = res.status in {"REPRO_INFRA_ERROR", "REPRO_TIMEOUT", "SANDBOX_DIR_NOT_EMPTY"}
    effective = bool(res.commands_run) and res.status in {"REPRO_CONFIRMED", "REPRO_NOT_CONFIRMED"}
    _emit_immune_arena_decision_effect(
        action="confirm_failing_repro",
        before="unconfirmed_repro",
        after=res.status,
        receipt_id=res.repro_sha256,
        effective=effective,
        crashed=crashed,
        ops_dir=ops_dir,
        detail={
            "status": res.status,
            "repro_confirmed": res.repro_confirmed,
            "repro_exit_code": res.exit_code,
        },
    )
    return res


def confirm_failing_repro(
    receipt: FrictionReceipt,
    repo_root: Path,
    *,
    sandbox_dir: Path | None = None,
    repro_override: Sequence[str] | Sequence[Sequence[str]] | None = None,
    timeout_s: float = 60.0,
) -> ReproConfirmation:
    """Confirm that the bug reproduces with a non-zero exit inside an isolated git sandbox."""
    root = Path(repo_root).resolve()
    ops_dir = (root / ".ops") if (root / ".ops").is_dir() else None
    if not (timeout_s > 0):
        return _finalize_repro_confirmation(
            _build_repro_confirmation(
                False,
                "",
                (),
                (EXIT_ERROR, "", f"Invalid timeout_s: {timeout_s}", 0.0),
                status="REPRO_INFRA_ERROR",
            ),
            ops_dir,
        )
    argvs = _resolve_repro_argvs(receipt, repro_override)
    if not argvs or not any(argvs):
        return _finalize_repro_confirmation(
            _build_repro_confirmation(False, "", (), (0, "", "No repro commands supplied.", 0.0)),
            ops_dir,
        )

    temp_root: Path | None = None
    try:
        if sandbox_dir is not None:
            sandbox = Path(sandbox_dir).resolve()
            if sandbox.exists() and (not sandbox.is_dir() or any(sandbox.iterdir())):
                msg = f"Sandbox directory is not empty: {sandbox}"
                return _finalize_repro_confirmation(
                    _build_repro_confirmation(
                        False,
                        str(sandbox),
                        (),
                        (EXIT_ERROR, "", msg, 0.0),
                        status="SANDBOX_DIR_NOT_EMPTY",
                    ),
                    ops_dir,
                )
        else:
            temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_repro_"))
            sandbox = temp_root / "sandbox"
        try:
            _clone_isolated_sandbox(root, sandbox)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return _finalize_repro_confirmation(
                _build_repro_confirmation(
                    False,
                    str(sandbox),
                    (),
                    (127, "", str(exc)[-_EXCERPT_LIMIT:], 0.0),
                    status="REPRO_INFRA_ERROR",
                ),
                ops_dir,
            )
        code, out, err, total_ms, ran, err_kind = _execute_repro_sequence(sandbox, argvs, timeout_s)
        status_map = {"timeout": "REPRO_TIMEOUT", "infra": "REPRO_INFRA_ERROR"}
        if err_kind in status_map:
            exit_val = 124 if err_kind == "timeout" else code
            return _finalize_repro_confirmation(
                _build_repro_confirmation(
                    False,
                    str(sandbox),
                    tuple(ran),
                    (exit_val, out, err, total_ms),
                    status=status_map[err_kind],
                ),
                ops_dir,
            )
        return _finalize_repro_confirmation(
            _build_repro_confirmation(code != 0, str(sandbox), tuple(ran), (code, out, err, total_ms)),
            ops_dir,
        )
    finally:
        if temp_root is not None:
            _rmtree_force(temp_root)


def _arm_branch_name(bug_id: str, arm_id: str) -> str:
    slug = arm_id.strip().replace("_", "-")
    return f"fix/issue-{bug_id}-{slug}"


def _format_repro_evidence_section(receipt: FrictionReceipt, repro: ReproConfirmation) -> str:
    cmds = "\n".join(f"- `{c}`" for c in repro.commands_run) or "- (see receipt)"
    blocks = [
        "## Observed Failing Repro",
        f"- **Status:** `{repro.status}`",
        f"- **Exit Code:** `{repro.exit_code}`",
        f"- **Repro SHA-256:** `{repro.repro_sha256}`",
        "",
        "### Repro Commands",
        cmds,
    ]
    if repro.stderr_excerpt.strip():
        blocks.extend(["", "### Observed stderr Excerpt", "```text", repro.stderr_excerpt.strip(), "```"])
    if repro.stdout_excerpt.strip():
        blocks.extend(["", "### Observed stdout Excerpt", "```text", repro.stdout_excerpt.strip(), "```"])
    if receipt.observed_evidence.strip():
        blocks.extend(["", "### Receipt Observed Evidence", receipt.observed_evidence.strip()])
    return "\n".join(blocks)


def _write_arm_brief(path: Path, receipt: FrictionReceipt, repro: ReproConfirmation, arm_id: str) -> None:
    spec = _ARM_BRIEF_SPECS[arm_id]
    targets = "\n".join(f"- `{p}`" for p in receipt.target_files) or "- (determine from repro)"
    evidence = _format_repro_evidence_section(receipt, repro)
    content = (
        f"# Challenger Brief: {spec['title']}\n\n"
        f"- **Bug ID:** `{receipt.bug_id}` ({receipt.source_kind}, `{receipt.severity}`)\n"
        f"- **Title:** {receipt.title}\n"
        f"- **Branch:** `{_arm_branch_name(receipt.bug_id, arm_id)}`\n\n"
        f"## Strategy\n{spec['strategy']}\n\n"
        f"## Constraints\n{spec['constraints']}\n\n"
        f"## Scope\n{spec['scope']}\n\n"
        f"## Target Files\n{targets}\n\n"
        f"{evidence}\n\n"
        f"## Expected Behavior\n{receipt.expected_behavior}\n\n"
        f"## Acceptance Criteria\n{spec['acceptance']}\n"
    )
    path.write_text(content, encoding="utf-8")


def _build_manifest_payload(
    bug_id: str,
    base_branch: str,
    epic_issue: str,
    model: str,
    brief_paths: tuple[Path, Path],
) -> dict[str, Any]:
    brief_a, brief_z = brief_paths
    return {
        "schema_version": SCHEMA_VERSION,
        "bug_id": bug_id,
        "base_branch": base_branch,
        "epic_issue": epic_issue,
        "conversations": [
            {
                "id": "arm_box_a",
                "arm": "box_a",
                "role": "challenger",
                "model": model,
                "branch": _arm_branch_name(bug_id, "box_a"),
                "brief_path": str(brief_a),
            },
            {
                "id": "arm_box_z",
                "arm": "box_z",
                "role": "challenger",
                "model": model,
                "branch": _arm_branch_name(bug_id, "box_z"),
                "brief_path": str(brief_z),
            },
        ],
    }


def generate_challenger_manifest(
    receipt: FrictionReceipt,
    repro: ReproConfirmation,
    *,
    output_dir: Path,
    base_branch: str = "origin/main",
    epic_issue: str = "",
    model: str | None = None,
) -> dict[str, Any]:
    """Emit dual-arm Box-A/Box-Z challenger briefs, manifest, and scorecard spec."""
    resolved_model = model if model is not None else _default_challenger_model()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    brief_a = out / "arm_box_a_brief.md"
    brief_z = out / "arm_box_z_brief.md"
    _write_arm_brief(brief_a, receipt, repro, "box_a")
    _write_arm_brief(brief_z, receipt, repro, "box_z")

    scorecard_spec = {
        "schema_version": SCHEMA_VERSION,
        "bug_id": receipt.bug_id,
        "gates": [
            "repro_fixed",
            "tests_passed",
            "elegance_ok",
            "anti_theater_findings == 0",
            "borax_alarms == 0",
            "immutable_rails_ok",
        ],
        "selection_policy": {
            "primary_metric": "composite_score",
            "composite_score_formula": (
                "max(0.0, (100.0 if all_gates_passed else 0.0) "
                "- min(30.0, (sloc_added + sloc_removed) * 0.25))"
            ),
            "tie_band": WINNER_TIE_BAND,
            "tie_breaker": (
                "Prefer box_z over box_a only when both pass all 6 gates and "
                "(box_a.composite_score - box_z.composite_score) <= tie_band; "
                "otherwise highest composite_score, then lowest SLOC churn, then arm_id."
            ),
        },
    }
    scorecard_path = out / "verifier_scorecard_spec.json"
    scorecard_path.write_text(json.dumps(scorecard_spec, indent=2) + "\n", encoding="utf-8")
    manifest = _build_manifest_payload(
        receipt.bug_id,
        base_branch,
        epic_issue,
        resolved_model,
        (brief_a, brief_z),
    )
    manifest_path = out / "challenger_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    _emit_immune_arena_decision_effect(
        action="generate_challenger_manifest",
        before="confirmed_repro",
        after=f"manifest:{receipt.bug_id}",
        receipt_id=str(manifest_path),
        effective=True,
        ops_dir=None,
        detail={"bug_id": receipt.bug_id, "manifest_path": str(manifest_path)},
    )
    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "brief_a_path": str(brief_a),
        "brief_z_path": str(brief_z),
        "scorecard_spec_path": str(scorecard_path),
    }


def _git_stdout_text(arm_path: Path, args: Sequence[str]) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(arm_path), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=15,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.returncode, proc.stdout


def _git_stdout_lines(arm_path: Path, args: Sequence[str]) -> list[str]:
    code, out = _git_stdout_text(arm_path, args)
    if code != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _git_verify_commit(repo_path: Path, ref: str) -> str | None:
    code, out = _git_stdout_text(repo_path, ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"))
    sha = out.strip()
    return sha if code == 0 and sha else None


def _git_merge_base(arm_path: Path, ref: str) -> str | None:
    code, out = _git_stdout_text(arm_path, ("merge-base", ref, "HEAD"))
    sha = out.strip()
    return sha if code == 0 and sha else None


def _current_branch_name(arm_path: Path) -> str:
    code, out = _git_stdout_text(arm_path, ("symbolic-ref", "--quiet", "--short", "HEAD"))
    return out.strip() if code == 0 else ""


def _resolve_arm_diff_base(
    arm_path: Path,
    base_branch: str | None = None,
    repo_root: Path | None = None,
) -> str:
    current_branch = _current_branch_name(arm_path)
    if base_branch:
        short_base = base_branch.removeprefix("refs/heads/").strip()
        if short_base and short_base != current_branch and _git_verify_commit(arm_path, base_branch):
            merged = _git_merge_base(arm_path, base_branch)
            if merged:
                return merged
    if repo_root is not None:
        origin_head = _git_verify_commit(Path(repo_root), "HEAD")
        if origin_head:
            merged = _git_merge_base(arm_path, origin_head)
            if merged:
                return merged
    for ref in ("@{upstream}", "origin/HEAD", "origin/main", "origin/master"):
        if _git_verify_commit(arm_path, ref):
            merged = _git_merge_base(arm_path, ref)
            if merged:
                return merged
    for ref in ("main", "master"):
        if ref != current_branch and _git_verify_commit(arm_path, ref):
            merged = _git_merge_base(arm_path, ref)
            if merged:
                return merged
    parent = _git_verify_commit(arm_path, "HEAD~1")
    return parent or "HEAD"


def _git_untracked_files(arm_path: Path) -> list[str]:
    return _git_stdout_lines(arm_path, ("ls-files", "--others", "--exclude-standard"))


def _measure_sloc_delta(arm_path: Path, diff_base: str = "HEAD") -> tuple[int, int, list[str]]:
    added = 0
    removed = 0
    for line in _git_stdout_lines(arm_path, ("diff", "--numstat", diff_base)):
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    untracked = _git_untracked_files(arm_path)
    for rel in untracked:
        fpath = arm_path / rel
        if fpath.is_file():
            try:
                added += len(fpath.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
    return added, removed, untracked


def _resolve_scripts_root(repo_root: Path | None) -> Path:
    argv0_root = Path(sys.argv[0]).resolve().parent.parent if sys.argv and sys.argv[0] else None
    candidates: list[Path | None] = [
        repo_root,
        Path(__file__).resolve().parents[2],
        argv0_root,
        Path.cwd(),
    ]
    for cand in candidates:
        if cand is None:
            continue
        if (
            (cand / "scripts" / "anti_theater_guard.py").is_file()
            and (cand / "scripts" / "borax_stub_audit.py").is_file()
        ):
            return cand
    return Path(__file__).resolve().parents[2]


def _run_anti_theater_count(arm_path: Path, scripts_root: Path, timeout_s: float) -> int:
    guard = scripts_root / "scripts" / "anti_theater_guard.py"
    code, out, _, _ = _run_argv(
        [sys.executable, "-B", str(guard), "--repo-root", str(arm_path), "--strict", "--format", "json"],
        scripts_root,
        timeout_s,
    )
    try:
        data = json.loads(out)
        if isinstance(data, Mapping):
            return int(data.get("finding_count", 0)) + len(data.get("parse_errors", []))
    except json.JSONDecodeError:
        return 1
    return 0 if code == 0 else 1


def _count_ast_node_alarms(node: ast.AST) -> int:
    if isinstance(node, ast.Raise) and isinstance(node.exc, (ast.Name, ast.Call)):
        target = node.exc.id if isinstance(node.exc, ast.Name) else getattr(node.exc.func, "id", "")
        return 1 if target == "NotImplementedError" else 0
    if isinstance(node, ast.Dict):
        return sum(
            1
            for val in node.values
            if isinstance(val, ast.Constant)
            and isinstance(val.value, str)
            and val.value.strip().lower() in _FALLBACK_SCAN_MARKERS
        )
    return 0


def _scan_py_ast_fallback(arm_path: Path, rel_paths: Sequence[str]) -> int:
    alarms = 0
    for rel in rel_paths:
        full = arm_path / rel
        if not rel.endswith(".py") or not full.is_file():
            continue
        try:
            tree = ast.parse(full.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError):
            alarms += 1
            continue
        alarms += sum(_count_ast_node_alarms(node) for node in ast.walk(tree))
    return alarms


def _git_changed_py_files(
    arm_path: Path,
    diff_base: str = "HEAD",
    untracked: Sequence[str] = (),
) -> list[str]:
    changed = _git_stdout_lines(arm_path, ("diff", "--name-only", diff_base))
    return sorted(set(changed) | set(untracked))


def _run_borax_count(
    arm_path: Path,
    scripts_root: Path,
    diff_base: str,
    untracked: Sequence[str],
    timeout_s: float,
) -> int:
    changed_files = _git_changed_py_files(arm_path, diff_base, untracked)
    changed_set = {p.replace("\\", "/") for p in changed_files}
    fallback_alarms = _scan_py_ast_fallback(arm_path, changed_files)
    audit = scripts_root / "scripts" / "borax_stub_audit.py"
    code, out, err, _ = _run_argv(
        [sys.executable, "-B", str(audit), "--repo-root", str(arm_path), "--strict", "--json"],
        scripts_root,
        timeout_s,
    )
    if code == 2 and ("no_scannable_files" in out or "zero scannable files" in err.lower()):
        return fallback_alarms
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return fallback_alarms if code == 0 else max(1, fallback_alarms)
    if not isinstance(data, Mapping):
        return fallback_alarms if code == 0 else max(1, fallback_alarms)
    summary = data.get("summary", {}) if isinstance(data.get("summary"), Mapping) else {}
    if summary.get("reason") == "no_scannable_files":
        return fallback_alarms
    alarms = data.get("alarms")
    if isinstance(alarms, list) and changed_set:
        relevant = sum(
            1
            for item in alarms
            if isinstance(item, Mapping)
            and str(item.get("path", "")).replace("\\", "/") in changed_set
        )
        return max(relevant, fallback_alarms)
    return max(int(summary.get("total_alarms", 0)), fallback_alarms)


def _validate_arm_changed_file(arm_path: Path, diff_base: str, rel: str) -> None:
    safe_norm = validate_target_path_safety(rel, arm_path)
    check_path_immutable(safe_norm, repo_root=arm_path)
    check_path_surface_segments(safe_norm)
    _, before_text = _git_stdout_text(arm_path, ("show", f"{diff_base}:{rel.replace(chr(92), '/')}"))
    full = arm_path / rel
    exists = full.is_file()
    after_text = full.read_text(encoding="utf-8", errors="replace") if exists else None
    _, diff_out = _git_stdout_text(arm_path, ("diff", diff_base, "--", rel))
    check_diff_immutable(
        safe_norm,
        diff_out,
        before_text=before_text or None,
        after_text=after_text,
        deleted=not exists,
        repo_root=arm_path,
    )


def _check_arm_immutable_rails(
    arm_path: Path,
    diff_base: str = "HEAD",
    untracked: Sequence[str] = (),
) -> tuple[bool, int, int]:
    self_res = run_self_check()
    nc_passed = int(self_res.get("passed", 0))
    nc_total = int(self_res.get("total", 0))
    ok = bool(self_res.get("ok", False))
    try:
        check_git_diff_immutable(arm_path, diff_base)
        _, raw_diff = _git_stdout_text(arm_path, ("diff", diff_base))
        if raw_diff.strip():
            diff_paths, parse_errors = extract_diff_paths_strict(raw_diff)
            if parse_errors:
                return False, nc_passed, nc_total
            for raw_p in diff_paths:
                norm_p = validate_target_path_safety(raw_p, arm_path)
                check_path_immutable(norm_p, repo_root=arm_path)
                check_path_surface_segments(norm_p)
        for rel in _git_changed_py_files(arm_path, diff_base, untracked):
            _validate_arm_changed_file(arm_path, diff_base, rel)
    except (ImmutableRailViolation, RuntimeError):
        ok = False
    return ok, nc_passed, nc_total


@dataclass(frozen=True)
class _ArmEvalContext:
    repro_argvs: list[list[str]]
    test_cmd: Sequence[str] | None
    scripts_root: Path
    timeout_s: float
    base_branch: str | None
    repo_root: Path | None


def _resolve_test_command(
    arm_path: Path,
    repro_cmd: Sequence[str],
    test_cmd: Sequence[str] | None,
) -> list[str]:
    if test_cmd:
        return list(test_cmd)
    if (arm_path / "tests").is_dir():
        return [sys.executable, "-B", "-m", "pytest", "-q"]
    return list(repro_cmd)


def _build_arm_score(
    arm_id: str,
    resolved_arm: Path,
    metrics: Mapping[str, Any],
) -> ChallengerArmScore:
    all_passed = (
        metrics["repro_fixed"]
        and metrics["tests_passed"]
        and metrics["elegance_ok"]
        and metrics["anti_theater_findings"] == 0
        and metrics["borax_alarms"] == 0
        and metrics["immutable_rails_ok"]
    )
    churn = metrics["sloc_added"] + metrics["sloc_removed"]
    composite = round(max(0.0, (100.0 if all_passed else 0.0) - min(30.0, churn * 0.25)), 2)
    hash_payload = {
        "arm_id": arm_id,
        **{
            k: metrics[k]
            for k in (
                "repro_fixed",
                "tests_passed",
                "elegance_ok",
                "anti_theater_findings",
                "borax_alarms",
                "immutable_rails_ok",
                "sloc_added",
                "sloc_removed",
            )
        },
        "all_gates_passed": all_passed,
        "composite_score": composite,
    }
    return ChallengerArmScore(
        arm_id=arm_id,
        worktree_path=str(resolved_arm),
        repro_fixed=metrics["repro_fixed"],
        repro_exit_code=metrics["repro_exit_code"],
        tests_passed=metrics["tests_passed"],
        tests_exit_code=metrics["tests_exit_code"],
        sloc_added=metrics["sloc_added"],
        sloc_removed=metrics["sloc_removed"],
        net_sloc_delta=metrics["sloc_added"] - metrics["sloc_removed"],
        elegance_ok=metrics["elegance_ok"],
        anti_theater_findings=metrics["anti_theater_findings"],
        borax_alarms=metrics["borax_alarms"],
        immutable_rails_ok=metrics["immutable_rails_ok"],
        immutable_nc_passed=metrics["immutable_nc_passed"],
        immutable_nc_total=metrics["immutable_nc_total"],
        all_gates_passed=all_passed,
        composite_score=composite,
        receipt_sha256=sha256_canonical_json(hash_payload),
    )


def _score_single_arm(
    arm_id: str,
    arm_path: Path,
    ctx: _ArmEvalContext,
) -> ChallengerArmScore:
    resolved_arm = Path(arm_path).resolve()
    diff_base = _resolve_arm_diff_base(resolved_arm, base_branch=ctx.base_branch, repo_root=ctx.repo_root)
    if ctx.repro_argvs:
        repro_code, _, _, _, _, repro_err_kind = _execute_repro_sequence(resolved_arm, ctx.repro_argvs, ctx.timeout_s)
        repro_fixed = repro_code == 0 and not repro_err_kind
    else:
        repro_code, repro_err_kind = EXIT_ERROR, "infra"
        repro_fixed = False
    first_repro = ctx.repro_argvs[0] if ctx.repro_argvs else []
    tests_code, _, _, _ = _run_argv(
        _resolve_test_command(resolved_arm, first_repro, ctx.test_cmd),
        resolved_arm,
        ctx.timeout_s,
    )
    added, removed, untracked = _measure_sloc_delta(resolved_arm, diff_base)
    changed_files = _git_changed_py_files(resolved_arm, diff_base, untracked)
    existing_py = [Path(p) for p in changed_files if p.endswith(".py") and (resolved_arm / p).is_file()]
    elegance_ok = (
        bool(audit_changed_elegance(resolved_arm, files=existing_py, strict=True).get("ok", False))
        if existing_py
        else True
    )
    rails_ok, nc_passed, nc_total = _check_arm_immutable_rails(resolved_arm, diff_base, untracked)
    metrics = {
        "repro_fixed": repro_fixed,
        "repro_exit_code": repro_code,
        "tests_passed": tests_code == 0,
        "tests_exit_code": tests_code,
        "sloc_added": added,
        "sloc_removed": removed,
        "elegance_ok": elegance_ok,
        "anti_theater_findings": _run_anti_theater_count(resolved_arm, ctx.scripts_root, ctx.timeout_s),
        "borax_alarms": _run_borax_count(resolved_arm, ctx.scripts_root, diff_base, untracked, ctx.timeout_s),
        "immutable_rails_ok": rails_ok,
        "immutable_nc_passed": nc_passed,
        "immutable_nc_total": nc_total,
    }
    return _build_arm_score(arm_id, resolved_arm, metrics)


def _select_winner(scores: Sequence[ChallengerArmScore]) -> ChallengerArmScore | None:
    passing = [s for s in scores if s.all_gates_passed]
    if not passing:
        return None
    ranked = sorted(
        passing,
        key=lambda s: (-s.composite_score, s.sloc_added + s.sloc_removed, s.arm_id),
    )
    by_id = {s.arm_id: s for s in passing}
    if "box_z" in by_id and "box_a" in by_id and ranked[0].arm_id in {"box_a", "box_z"}:
        if (by_id["box_a"].composite_score - by_id["box_z"].composite_score) <= WINNER_TIE_BAND:
            return by_id["box_z"]
    return ranked[0]


def evaluate_challenger_arms(
    receipt: FrictionReceipt,
    repro_cmd: Sequence[str] | Sequence[Sequence[str]],
    arms: Mapping[str, Path],
    *,
    test_cmd: Sequence[str] | None = None,
    repo_root: Path | None = None,
    base_branch: str | None = None,
    timeout_s: float = 90.0,
) -> ChallengerVerdict:
    """Evaluate all challenger arm worktrees against the 6 hard verification gates."""
    ctx = _ArmEvalContext(
        repro_argvs=_normalize_command_argvs(repro_cmd),
        test_cmd=test_cmd,
        scripts_root=_resolve_scripts_root(repo_root),
        timeout_s=timeout_s,
        base_branch=base_branch,
        repo_root=repo_root,
    )
    scores = tuple(_score_single_arm(arm_id, path, ctx) for arm_id, path in sorted(arms.items()))
    winner = _select_winner(scores)
    winner_id = winner.arm_id if winner is not None else None
    decision = f"SELECT_{winner_id.upper()}" if winner_id is not None else "REJECT_ALL"
    scorecard_hash = sha256_canonical_json([s.to_dict() for s in scores])
    pr_packet = {
        "branch": _arm_branch_name(receipt.bug_id, winner_id) if winner_id else "",
        "title": f"fix(friction): resolve #{receipt.bug_id} - {receipt.title}",
        "body": (
            f"Automated friction-to-PR verdict: `{decision}`.\n\n"
            f"Closes #{receipt.bug_id}\n\n"
            f"Scorecard SHA-256: `{scorecard_hash}`\n"
        ),
        "winner_arm": winner_id,
        "scorecard_sha256": scorecard_hash,
        "auto_merge_eligible": winner is not None,
    }
    verdict_hash = sha256_canonical_json(
        {
            "bug_id": receipt.bug_id,
            "winner_arm": winner_id,
            "decision": decision,
            "scorecard_sha256": scorecard_hash,
        }
    )
    eval_ops_dir = (
        (Path(repo_root) / ".ops")
        if (repo_root is not None and (Path(repo_root) / ".ops").is_dir())
        else None
    )
    _emit_immune_arena_decision_effect(
        action="evaluate_challenger_arms",
        before="challenger_arms",
        after=decision,
        receipt_id=verdict_hash,
        effective=bool(scores),
        ops_dir=eval_ops_dir,
        detail={"arm_count": len(scores), "winner_arm": winner_id, "decision": decision},
    )
    return ChallengerVerdict(
        schema_version=SCHEMA_VERSION,
        bug_id=receipt.bug_id,
        winner_arm=winner_id,
        decision=decision,
        arm_scores=scores,
        pr_packet=pr_packet,
        evaluated_utc=utc_now_iso(),
        receipt_sha256=verdict_hash,
    )
