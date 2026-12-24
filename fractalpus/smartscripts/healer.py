"""SmartScripts Self-Healing Engine: deterministic + pluggable step repair,
safety validation, tail re-execution, postcondition gating, immutable vN+1
minting, and sidecar health.json tracking.

Pure Python 3.10+ stdlib implementation.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Sequence

from fractalpus.smartscripts._primitives import _evaluate_condition, _utc_now_iso
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
    validate_step_safety,
)

if TYPE_CHECKING:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

__all__ = [
    "StepFailureContext",
    "RepairProposal",
    "HealResult",
    "RepairStrategy",
    "propose_deterministic_repair",
    "SelfHealingEngine",
    "main",
]

_TIMEOUT_HINTS: tuple[str, ...] = ("timeout", "timed out", "timeoutexpired")
_TRANSIENT_HINTS: tuple[str, ...] = (
    "connection",
    "temporarily unavailable",
    "rate limit",
    "locked",
    "busy",
    "connection reset",
    "try again",
    "econnreset",
    "timeout",
)
_MAX_TIMEOUT_S = 600.0
_MAX_RETRY_MAX = 3
_MIN_RETRY_BACKOFF_S = 0.25


# ---------------------------------------------------------------------------
# Dataclasses & type alias
# ---------------------------------------------------------------------------


@dataclass
class StepFailureContext:
    skill_id: str
    version: int
    failed_step_index: int
    failed_step: SmartScriptStep
    resolved_params: dict[str, Any]
    inputs: dict[str, Any]
    prior_step_outputs: list[dict[str, Any]]
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    error_message: str = ""
    postcondition_violations: list[str] = field(default_factory=list)


@dataclass
class RepairProposal:
    patched_step: SmartScriptStep
    reason: str
    patch_diff: dict[str, Any]
    repair_tokens_used: int = 0
    strategy_name: str = ""


@dataclass
class HealResult:
    healed: bool
    new_version: int | None = None
    new_manifest_path: str | None = None
    new_script_path: str | None = None
    repair_reason: str = ""
    patch_diff: dict[str, Any] | None = None
    strategy_name: str = ""
    tokens_used: int = 0
    step_outputs: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    error_message: str = ""
    postcondition_violations: list[str] = field(default_factory=list)


RepairStrategy = Callable[[StepFailureContext, SmartScriptManifest], RepairProposal | None]


# ---------------------------------------------------------------------------
# Sidecar health.json helpers (preserves immutable vN SHA-256 seal)
# ---------------------------------------------------------------------------


_HEALTH_LOCKS_GUARD = threading.Lock()
_HEALTH_LOCKS: dict[str, threading.Lock] = {}


def _get_health_lock(skill_dir: Path) -> threading.Lock:
    key = str(skill_dir.resolve())
    with _HEALTH_LOCKS_GUARD:
        lock = _HEALTH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _HEALTH_LOCKS[key] = lock
        return lock


@contextmanager
def _health_lock(skill_dir: Path) -> Iterator[None]:
    """Acquire both an in-process thread lock and a best-effort cross-process file lock."""
    skill_dir.mkdir(parents=True, exist_ok=True)
    lock_path = skill_dir / ".health.lock"
    tlock = _get_health_lock(skill_dir)
    with tlock:
        fh = None
        locked = False
        try:
            fh = open(lock_path, "a+b")
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
        except OSError:
            pass
        try:
            yield
        finally:
            if fh is not None:
                if locked:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


def _health_path(skill_dir: Path) -> Path:
    return skill_dir / "health.json"


def _load_health(skill_dir: Path, skill_id: str) -> dict[str, Any]:
    path = _health_path(skill_dir)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("versions"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"skill_id": skill_id, "versions": {}}


def _save_health_atomic(skill_dir: Path, payload: dict[str, Any]) -> None:
    skill_dir.mkdir(parents=True, exist_ok=True)
    target = _health_path(skill_dir)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".health.",
        suffix=".tmp",
        dir=str(skill_dir),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _apply_flag_hints_to_params(
    params: dict[str, Any],
    flag_hints: dict[str, str],
    haystack: str,
) -> tuple[dict[str, Any], list[dict[str, str]], dict[str, Any]]:
    """Apply flag_hints to ``params['argv']`` (shell steps) or string/list-of-string
    parameter values (e.g. ``python_callable`` steps) without mutating ``params``.
    """
    new_params = copy.deepcopy(params)
    applied: list[dict[str, str]] = []
    diff: dict[str, Any] = {}
    if not flag_hints:
        return new_params, applied, diff

    argv = new_params.get("argv")
    if isinstance(argv, list) and all(isinstance(a, str) for a in argv):
        new_argv = list(argv)
        for bad, replacement in flag_hints.items():
            if not bad:
                continue
            changed = False
            for idx, token in enumerate(new_argv):
                if token == bad:
                    new_argv[idx] = replacement
                    changed = True
                elif bad in token:
                    new_argv[idx] = token.replace(bad, replacement)
                    changed = True
            if changed:
                applied.append({"from": bad, "to": replacement})
        if applied:
            new_params["argv"] = new_argv
            diff["params.argv"] = {"old": argv, "new": new_argv}
        return new_params, applied, diff

    # Non-shell steps (e.g. python_callable): inspect string and list[str] param values
    for key, val in list(new_params.items()):
        if isinstance(val, str):
            updated = val
            for bad, replacement in flag_hints.items():
                if not bad:
                    continue
                if bad in updated and (not haystack or bad in haystack or bad in val):
                    updated = updated.replace(bad, replacement)
                    applied.append({"field": key, "from": bad, "to": replacement})
            if updated != val:
                new_params[key] = updated
                diff[f"params.{key}"] = {"old": val, "new": updated}
        elif isinstance(val, list) and all(isinstance(a, str) for a in val):
            updated_list = list(val)
            list_changed = False
            for bad, replacement in flag_hints.items():
                if not bad:
                    continue
                for idx, token in enumerate(updated_list):
                    if token == bad:
                        updated_list[idx] = replacement
                        list_changed = True
                        applied.append({"field": key, "from": bad, "to": replacement})
                    elif bad in token:
                        updated_list[idx] = token.replace(bad, replacement)
                        list_changed = True
                        applied.append({"field": key, "from": bad, "to": replacement})
            if list_changed:
                new_params[key] = updated_list
                diff[f"params.{key}"] = {"old": val, "new": updated_list}

    return new_params, applied, diff


def propose_deterministic_repair(
    failure_ctx: StepFailureContext,
    *,
    flag_hints: dict[str, str] | None = None,
    strategy_name: str = "deterministic_repair",
) -> RepairProposal | None:
    """Shared deterministic 0-token repair helper for both shell and python_callable steps.

    Attempts, in order:
    1. Apply ``flag_hints`` to ``params['argv']`` or string/list-of-string params.
    2. Bump ``timeout_s`` on timeout-like errors.
    3. Bump ``retry_max`` (and ``retry_backoff_s``) on transient-like errors.
    """
    patched = copy.deepcopy(failure_ctx.failed_step)
    changes: dict[str, Any] = {}
    reasons: list[str] = []
    haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}"
    haystack_lower = haystack.lower()

    if flag_hints and isinstance(patched.params, dict):
        new_params, applied, param_diff = _apply_flag_hints_to_params(
            patched.params, flag_hints, haystack
        )
        if applied:
            patched.params = new_params
            changes.update(param_diff)
            changes["hints"] = applied
            reasons.append(f"repaired drifted flag(s) via flag_hints ({len(applied)} rule(s))")

    if any(hint in haystack_lower for hint in _TIMEOUT_HINTS):
        old_t = float(patched.timeout_s)
        if old_t < _MAX_TIMEOUT_S:
            new_t = min(max(old_t * 2.0, old_t + 30.0), _MAX_TIMEOUT_S)
            if new_t > old_t:
                patched.timeout_s = new_t
                changes["timeout_s"] = {"old": old_t, "new": new_t}
                reasons.append(f"bumped timeout_s from {old_t} to {new_t}")

    if any(hint in haystack_lower for hint in _TRANSIENT_HINTS):
        old_r = int(patched.retry_max)
        if old_r < _MAX_RETRY_MAX:
            new_r = min(old_r + 1, _MAX_RETRY_MAX)
            old_b = float(patched.retry_backoff_s)
            new_b = max(old_b, _MIN_RETRY_BACKOFF_S)
            patched.retry_max = new_r
            patched.retry_backoff_s = new_b
            changes["retry_max"] = {"old": old_r, "new": new_r}
            changes["retry_backoff_s"] = {"old": old_b, "new": new_b}
            reasons.append(f"bumped retry_max from {old_r} to {new_r}")

    if not changes:
        return None

    return RepairProposal(
        patched_step=patched,
        reason="; ".join(reasons),
        patch_diff=changes,
        repair_tokens_used=0,
        strategy_name=strategy_name,
    )


def _merge_outputs(step_outputs: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for entry in step_outputs:
        if not isinstance(entry, dict):
            continue
        out = entry.get("outputs")
        if isinstance(out, dict):
            merged.update(copy.deepcopy(out))
    return merged


def _validate_proposal_safety(step: SmartScriptStep) -> tuple[bool, str]:
    ok, reason = validate_step_safety(step)
    if not ok:
        return False, reason
    if step.step_kind == "shell":
        params = step.params if isinstance(step.params, dict) else {}
        if params.get("shell") is True:
            return False, "shell=True is forbidden on shell steps"
        argv = params.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            return False, "shell step argv must be a non-empty list of strings"
    return True, "ok"


# ---------------------------------------------------------------------------
# SelfHealingEngine
# ---------------------------------------------------------------------------


class SelfHealingEngine:
    """Applies deterministic or callback-provided step repairs, validates safety,
    re-executes only the failed step and remaining tail, verifies postconditions,
    and mints an immutable vN+1 version on success.
    """

    def __init__(
        self,
        repair_callback: RepairStrategy | None = None,
        max_consecutive_failures: int = 3,
        flag_hints: dict[str, str] | None = None,
    ) -> None:
        self.repair_callback = repair_callback
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.flag_hints: dict[str, str] = dict(flag_hints) if flag_hints else {}

    def _record_failure(
        self,
        skill_dir: Path,
        skill_id: str,
        version: int,
        error_message: str,
    ) -> None:
        with _health_lock(skill_dir):
            health = _load_health(skill_dir, skill_id)
            v_key = str(version)
            entry = health["versions"].get(v_key)
            if not isinstance(entry, dict):
                entry = {
                    "consecutive_failures": 0,
                    "degraded": False,
                    "last_failure_utc": "",
                    "last_error": "",
                }
            count = int(entry.get("consecutive_failures", 0)) + 1
            entry["consecutive_failures"] = count
            entry["degraded"] = count >= self.max_consecutive_failures
            entry["last_failure_utc"] = _utc_now_iso()
            entry["last_error"] = str(error_message)
            health["skill_id"] = skill_id
            health["versions"][v_key] = entry
            _save_health_atomic(skill_dir, health)

    def _reset_health(
        self,
        skill_dir: Path,
        skill_id: str,
        version: int,
    ) -> None:
        with _health_lock(skill_dir):
            health = _load_health(skill_dir, skill_id)
            v_key = str(version)
            entry = health["versions"].get(v_key)
            if not isinstance(entry, dict):
                entry = {}
            entry["consecutive_failures"] = 0
            entry["degraded"] = False
            entry["last_failure_utc"] = str(entry.get("last_failure_utc", ""))
            entry["last_error"] = str(entry.get("last_error", ""))
            health["skill_id"] = skill_id
            health["versions"][v_key] = entry
            _save_health_atomic(skill_dir, health)

    def _propose_deterministic_timeout_bump(
        self,
        failure_ctx: StepFailureContext,
    ) -> RepairProposal | None:
        haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}".lower()
        if not any(hint in haystack for hint in _TIMEOUT_HINTS):
            return None
        cur = float(failure_ctx.failed_step.timeout_s)
        if cur >= _MAX_TIMEOUT_S:
            return None
        new_timeout = min(max(cur * 2.0, cur + 30.0), _MAX_TIMEOUT_S)
        patched = copy.deepcopy(failure_ctx.failed_step)
        patched.timeout_s = new_timeout
        return RepairProposal(
            patched_step=patched,
            reason=f"Bumped timeout_s from {cur} to {new_timeout} after timeout error",
            patch_diff={"field": "timeout_s", "old": cur, "new": new_timeout},
            repair_tokens_used=0,
            strategy_name="deterministic_timeout_bump",
        )

    def _propose_deterministic_retry_bump(
        self,
        failure_ctx: StepFailureContext,
    ) -> RepairProposal | None:
        haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}".lower()
        if not any(hint in haystack for hint in _TRANSIENT_HINTS):
            return None
        cur_retry = int(failure_ctx.failed_step.retry_max)
        if cur_retry >= _MAX_RETRY_MAX:
            return None
        new_retry = min(cur_retry + 1, _MAX_RETRY_MAX)
        cur_backoff = float(failure_ctx.failed_step.retry_backoff_s)
        new_backoff = max(cur_backoff, _MIN_RETRY_BACKOFF_S)
        patched = copy.deepcopy(failure_ctx.failed_step)
        patched.retry_max = new_retry
        patched.retry_backoff_s = new_backoff
        return RepairProposal(
            patched_step=patched,
            reason=f"Bumped retry_max from {cur_retry} to {new_retry} after transient error",
            patch_diff={
                "retry_max": {"old": cur_retry, "new": new_retry},
                "retry_backoff_s": {"old": cur_backoff, "new": new_backoff},
            },
            repair_tokens_used=0,
            strategy_name="deterministic_retry_bump",
        )

    def _propose_deterministic_flag_hint(
        self,
        failure_ctx: StepFailureContext,
    ) -> RepairProposal | None:
        if not self.flag_hints:
            return None
        haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}"
        patched = copy.deepcopy(failure_ctx.failed_step)
        argv = patched.params.get("argv") if isinstance(patched.params, dict) else None
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            return None
        new_argv = list(argv)
        applied: list[dict[str, str]] = []
        for bad, replacement in self.flag_hints.items():
            if not bad or bad not in haystack:
                continue
            changed = False
            for idx, token in enumerate(new_argv):
                if token == bad:
                    new_argv[idx] = replacement
                    changed = True
                elif bad in token:
                    new_argv[idx] = token.replace(bad, replacement)
                    changed = True
            if changed:
                applied.append({"from": bad, "to": replacement})
        if not applied:
            return None
        patched.params["argv"] = new_argv
        return RepairProposal(
            patched_step=patched,
            reason=f"Applied deterministic flag/path hint repair ({len(applied)} rule(s))",
            patch_diff={"field": "params.argv", "old": argv, "new": new_argv, "hints": applied},
            repair_tokens_used=0,
            strategy_name="deterministic_flag_hint",
        )

    def _propose_repair(
        self,
        failure_ctx: StepFailureContext,
        manifest: SmartScriptManifest,
    ) -> tuple[RepairProposal | None, str]:
        for strategy_fn in (
            self._propose_deterministic_timeout_bump,
            self._propose_deterministic_retry_bump,
            self._propose_deterministic_flag_hint,
        ):
            proposal = strategy_fn(failure_ctx)
            if proposal is not None:
                return proposal, ""

        if self.repair_callback is not None:
            try:
                proposal = self.repair_callback(failure_ctx, manifest)
            except Exception as exc:
                return None, f"repair_callback raised {type(exc).__name__}: {exc}"
            if proposal is not None:
                return proposal, ""

        return None, "no applicable repair proposal found"

    def heal_and_resume(
        self,
        runtime: SmartScriptRuntime,
        manifest: SmartScriptManifest,
        failure_ctx: StepFailureContext,
        effective_inputs: dict[str, Any],
    ) -> HealResult:
        skill_dir = Path(runtime.store.skill_dir(manifest.skill_id))
        proposal, propose_err = self._propose_repair(failure_ctx, manifest)
        if proposal is None:
            msg = propose_err or "no repair proposal generated"
            self._record_failure(skill_dir, manifest.skill_id, manifest.version, msg)
            return HealResult(healed=False, error_message=msg)

        safe_ok, safe_reason = _validate_proposal_safety(proposal.patched_step)
        if not safe_ok:
            msg = f"repair proposal rejected by safety rail: {safe_reason}"
            self._record_failure(skill_dir, manifest.skill_id, manifest.version, msg)
            return HealResult(
                healed=False,
                repair_reason=proposal.reason,
                patch_diff=proposal.patch_diff,
                strategy_name=proposal.strategy_name,
                tokens_used=int(proposal.repair_tokens_used),
                error_message=msg,
            )

        candidate_steps = copy.deepcopy(manifest.steps)
        target_pos: int | None = None
        for idx, st in enumerate(candidate_steps):
            if st.step_index == failure_ctx.failed_step_index:
                target_pos = idx
                break
        if target_pos is None and 0 <= failure_ctx.failed_step_index < len(candidate_steps):
            target_pos = failure_ctx.failed_step_index
        if target_pos is None:
            msg = f"failed_step_index {failure_ctx.failed_step_index} not found in manifest steps"
            self._record_failure(skill_dir, manifest.skill_id, manifest.version, msg)
            return HealResult(
                healed=False,
                repair_reason=proposal.reason,
                patch_diff=proposal.patch_diff,
                strategy_name=proposal.strategy_name,
                tokens_used=int(proposal.repair_tokens_used),
                error_message=msg,
            )

        candidate_steps[target_pos] = copy.deepcopy(proposal.patched_step)

        step_outputs: list[dict[str, Any]] = copy.deepcopy(failure_ctx.prior_step_outputs)
        aggregate_outputs = _merge_outputs(step_outputs)
        total_tokens = int(proposal.repair_tokens_used)

        for step in candidate_steps[target_pos:]:
            context: dict[str, Any] = {
                "inputs": effective_inputs,
                "outputs": aggregate_outputs,
                "steps": step_outputs,
            }
            if step.when is not None:
                cond_ok, _ = _evaluate_condition(step.when, context)
                if not cond_ok:
                    step_outputs.append(
                        {
                            "step_index": step.step_index,
                            "skipped": True,
                            "outputs": {},
                            "exit_code": 0,
                            "succeeded": True,
                        }
                    )
                    continue

            try:
                resolved_params = runtime.render_step_params(
                    step.params, effective_inputs, step_outputs
                )
            except (KeyError, IndexError) as exc:
                msg = f"template_render_failed at step {step.step_index}: {exc}"
                self._record_failure(skill_dir, manifest.skill_id, manifest.version, msg)
                return HealResult(
                    healed=False,
                    repair_reason=proposal.reason,
                    patch_diff=proposal.patch_diff,
                    strategy_name=proposal.strategy_name,
                    tokens_used=total_tokens,
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    error_message=msg,
                )
            step_res = runtime.execute_step(step, resolved_params, context)
            step_tokens = int(step_res.get("tokens_used", 0)) if isinstance(step_res, dict) else 0
            total_tokens += step_tokens

            succeeded = bool(step_res.get("succeeded", False)) if isinstance(step_res, dict) else False
            if isinstance(step_res, dict):
                step_outputs.append(step_res)
                if isinstance(step_res.get("outputs"), dict):
                    aggregate_outputs.update(copy.deepcopy(step_res["outputs"]))

            if not succeeded and not step.optional:
                err_msg = ""
                if isinstance(step_res, dict):
                    err_msg = str(
                        step_res.get("error_message")
                        or step_res.get("stderr")
                        or f"step {step.step_index} failed with exit_code={step_res.get('exit_code')}"
                    )
                else:
                    err_msg = f"step {step.step_index} failed during heal re-execution"
                self._record_failure(skill_dir, manifest.skill_id, manifest.version, err_msg)
                return HealResult(
                    healed=False,
                    repair_reason=proposal.reason,
                    patch_diff=proposal.patch_diff,
                    strategy_name=proposal.strategy_name,
                    tokens_used=total_tokens,
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    error_message=err_msg,
                )

        # Strictly verify ALL postconditions
        post_context: dict[str, Any] = {
            "inputs": effective_inputs,
            "outputs": aggregate_outputs,
            "steps": step_outputs,
        }
        violations: list[str] = []
        for cond in manifest.postconditions:
            ok, detail = _evaluate_condition(cond, post_context)
            if not ok:
                violations.append(detail)
        if violations:
            msg = f"postcondition violations after repair: {'; '.join(violations)}"
            self._record_failure(skill_dir, manifest.skill_id, manifest.version, msg)
            return HealResult(
                healed=False,
                repair_reason=proposal.reason,
                patch_diff=proposal.patch_diff,
                strategy_name=proposal.strategy_name,
                tokens_used=total_tokens,
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                error_message=msg,
                postcondition_violations=violations,
            )

        # Verified success: mint immutable vN+1 and reset sidecar health
        new_manifest, new_script_path, new_manifest_path = mint_patched_version(
            manifest,
            candidate_steps,
            out_dir=runtime.store.store_dir,
            heal_reason=proposal.reason,
            heal_patch=proposal.patch_diff,
        )
        self._reset_health(skill_dir, manifest.skill_id, manifest.version)

        return HealResult(
            healed=True,
            new_version=new_manifest.version,
            new_manifest_path=str(new_manifest_path),
            new_script_path=str(new_script_path),
            repair_reason=proposal.reason,
            patch_diff=proposal.patch_diff,
            strategy_name=proposal.strategy_name,
            tokens_used=total_tokens,
            step_outputs=step_outputs,
            outputs=aggregate_outputs,
        )


def _parse_typed_value(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _parse_inputs(pairs: Sequence[str] | None) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    if not pairs:
        return inputs
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        inputs[key] = _parse_typed_value(value)
    return inputs


def _parse_flag_hints(pairs: Sequence[str] | None) -> dict[str, str]:
    hints: dict[str, str] = {}
    if not pairs:
        return hints
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --flag-hint {item!r}: expected OLD=NEW")
        old, new = item.split("=", 1)
        if not old:
            raise ValueError(f"Invalid --flag-hint {item!r}: OLD cannot be empty")
        hints[old] = new
    return hints


def main(argv: Sequence[str] | None = None) -> int:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts.healer",
        description="Run a SmartScript with SelfHealingEngine enabled.",
    )
    parser.add_argument("skill_id", help="Skill ID to run and heal.")
    parser.add_argument(
        "--store-dir",
        default=None,
        help="SmartScript store directory (defaults to .ops/smartscripts or <sandbox>/.ops/smartscripts).",
    )
    parser.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Input key=value pair (repeatable).",
    )
    parser.add_argument(
        "--version",
        type=int,
        default=None,
        help="Specific version number (defaults to active version).",
    )
    parser.add_argument(
        "--flag-hint",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="Flag replacement hint OLD=NEW (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    try:
        inputs = _parse_inputs(args.input)
        cli_hints = _parse_flag_hints(args.flag_hint)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.sandbox is not None:
        sandbox_path = Path(args.sandbox)
        inputs.setdefault("repo_root", str(sandbox_path.resolve()))
        resolved_store_dir = (
            args.store_dir
            if args.store_dir is not None
            else str(sandbox_path / ".ops" / "smartscripts")
        )
    else:
        resolved_store_dir = (
            args.store_dir if args.store_dir is not None else ".ops/smartscripts"
        )

    merged_hints: dict[str, str] = {}
    from fractalpus.smartscripts.fleet_ops import (
        build_fleet_repair_callback,
        get_fleet_catalog,
    )

    catalog = get_fleet_catalog()
    spec = catalog.get(args.skill_id)
    if spec is not None:
        merged_hints.update(spec.default_flag_hints)
    merged_hints.update(cli_hints)
    repair_callback: RepairStrategy | None = build_fleet_repair_callback(merged_hints)

    engine = SelfHealingEngine(
        flag_hints=merged_hints,
        repair_callback=repair_callback,
    )
    runtime = SmartScriptRuntime(store_dir=resolved_store_dir, healer=engine)
    receipt = runtime.run(
        args.skill_id,
        inputs,
        version=args.version,
        auto_heal=True,
    )

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True, default=str))
    else:
        print(
            f"heal skill_id={receipt.skill_id} version={receipt.version} "
            f"success={receipt.success} healed={receipt.healed} "
            f"latency_ms={receipt.latency_ms:.1f} tokens_used={receipt.tokens_used}"
        )

    return 0 if receipt.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
