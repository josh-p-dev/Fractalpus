"""SmartScripts Self-Healing Engine: deterministic + pluggable step repair,
safety validation, tail re-execution, postcondition gating, immutable vN+1
minting, and sidecar health.json tracking.

Pure Python 3.10+ stdlib implementation.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence

from fractalpus.smartscripts._primitives import _evaluate_condition, _utc_now_iso
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
    refresh_capability_index,
    validate_step_safety,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

if TYPE_CHECKING:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

__all__ = [
    "StepFailureContext",
    "RepairProposal",
    "HealResult",
    "RepairStrategy",
    "propose_deterministic_repair",
    "propose_cli_flag_drift_repair",
    "build_hosted_jev_drift_resolver",
    "SelfHealingEngine",
    "main",
]

_BROWSER_DETECT_KEYS: frozenset[str] = frozenset(
    {
        "url_pattern",
        "css_selector",
        "ax_role",
        "ax_name",
        "data_testid",
        "dom_assertion",
        "selector",
    }
)
_VALID_DRIFT_KINDS: frozenset[str] = frozenset(
    {
        "missing_selector",
        "missing_uia_node",
        "pixel_hash_delta",
        "postcondition_mismatch",
        "window_mismatch",
        "url_mismatch",
        "timeout",
        "execution_error",
    }
)

_TIMEOUT_HINTS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "timeoutexpired",
    "exit_code 124",
    "exit code 124",
    "code 124",
)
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
    "http 429",
    "http 502",
    "http 503",
    "winerror 32",
    "being used by another process",
)
_MAX_TIMEOUT_S = 600.0
_MIN_ADAPTIVE_TIMEOUT_S = 180.0
_MAX_RETRY_MAX = 3
_MIN_RETRY_BACKOFF_S = 0.25
_UUID_OR_LANE_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\{\{(?:lane_id|conversation_id|cid|shift_id|old_shift_id)\}\})$"
)
_UNRECOGNIZED_FLAG_RE = re.compile(
    r"(?:unrecognized arguments?|unknown (?:option|flag)|no such option):\s*(--[A-Za-z0-9][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)
_HELP_FLAG_RE = re.compile(r"(?:^|[\s,\[])(--[a-zA-Z0-9][a-zA-Z0-9_-]*)")
_SAFE_HELP_CLIS: frozenset[str] = frozenset({"fractalpus", "git", "gh", "python", "python3", "py"})
_SUBCOMMAND_FLAG_DRIFT_MAP: dict[tuple[str, str], dict[str, str]] = {
    ("bus", "send"): {"--cid": "--to"},
    ("bus", "retire"): {"--cid": "--conversation-id", "--arch": "--archive"},
    ("bus", "rebind"): {"--from": "--from-parent", "--to": "--to-parent"},
    ("pr", "merge"): {"--squash-merge": "--squash"},
}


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
    jit_root: Path | None = None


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
    """Serialize health transitions across threads and processes."""
    skill_dir.mkdir(parents=True, exist_ok=True)
    lock_path = skill_dir / ".health.lock"
    tlock = _get_health_lock(skill_dir)
    with tlock, lock_path.open("a+b") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _step_index_or_default(step: Any, idx: int) -> int:
    raw = getattr(step, "step_index", None)
    if raw is None and isinstance(step, Mapping):
        raw = step.get("step_index")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return idx


def _read_state_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected a state object in {path}")
    return data


def _health_snapshot(
    skill_dir: Path, version: int | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Read both records under the caller's health lock. A veto in either wins."""
    try:
        health = _read_state_file(skill_dir / "health.json")
        active = _read_state_file(skill_dir / "active.json")
    except (OSError, ValueError):
        return "invalid", {}, {}
    states = {
        str(record.get(key, "")).strip().lower()
        for record in (health, active)
        for key in ("health_state", "skill_status", "status", "state")
    }
    for veto in ("retired", "quarantined"):
        if veto in states or health.get(veto) or active.get(veto):
            return veto, health, active
    if version is not None and active and str(active.get("active_version")) != str(version):
        return "stale_version", health, active
    if "degraded" in states or health.get("degraded") or active.get("degraded"):
        return "degraded", health, active
    if "cooling" in states:
        return "cooling", health, active
    return "healthy", health, active


_HEALTH_VETO_STATES: frozenset[str] = frozenset({"retired", "quarantined"})
_HEALTH_DEGRADED_STATES: frozenset[str] = frozenset({"degraded", "quarantined", "retired"})
DEFAULT_FAILURE_TAIL_LIMIT: int = 800


def sync_health_record_fields(
    record: dict[str, Any],
    state: str,
    *,
    skill_id: str | None = None,
) -> dict[str, Any]:
    """Synchronize canonical health/status fields in a ``health.json`` or ``active.json`` dict.

    Ensures ``health_state``, ``health``, ``status``, ``skill_status``,
    ``degraded``, ``quarantined``, and ``retired`` never contradict each other.
    """
    norm_state = str(state or "").strip().lower() or "unknown"
    is_active = norm_state in {"healthy", "cooling"}
    lifecycle_status = "active" if is_active else norm_state
    if skill_id:
        record["skill_id"] = skill_id
    record["health_state"] = norm_state
    record["health"] = norm_state
    record["skill_status"] = lifecycle_status
    record["status"] = lifecycle_status
    record["degraded"] = norm_state in _HEALTH_DEGRADED_STATES
    record["quarantined"] = norm_state == "quarantined"
    record["retired"] = norm_state == "retired"
    return record


def bounded_redacted_tail(
    text: str | None,
    *,
    limit: int = DEFAULT_FAILURE_TAIL_LIMIT,
) -> str:
    """Return a bounded, secret-redacted tail excerpt for failure diagnostics."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    try:
        from fractalpus.smartscripts.depot_harness_bridge import scrub_airlock_payload

        cleaned, _ = scrub_airlock_payload(cleaned)
    except ImportError:  # fail-safe redaction fallback when bridge is unavailable
        pass
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    dropped = len(cleaned) - limit
    return f"...[truncated {dropped} chars]\n{cleaned[-limit:]}"


def _health_path(skill_dir: Path) -> Path:
    return skill_dir / "health.json"


def _load_health(skill_dir: Path, skill_id: str) -> dict[str, Any]:
    path = _health_path(skill_dir)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not isinstance(data.get("versions"), dict):
                    data["versions"] = {}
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


def _write_json_atomic(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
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


def _coerce_roi_norm_milli(value: Any) -> tuple[int, int, int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        if all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            return (value[0], value[1], value[2], value[3])
    return None


def build_hosted_jev_drift_resolver(
    *,
    vision_client: Any = None,
    model_id: str = "jev-1.16.0",
) -> Any:
    """Build a HostedJevVisionDriftResolver for hosted jev-1.16.0 Vision drift repair."""
    from fractalpus.smartscripts.trajectory_cerebellum import (
        HostedJevVisionDriftResolver,
    )

    return HostedJevVisionDriftResolver(
        vision_client=vision_client,
        model_id=model_id,
    )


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


def _extract_help_flags_for_argv(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_s: float = 15.0,
) -> set[str]:
    """Query ``--help`` for safe known CLIs to discover valid long flags."""
    if not argv:
        return set()
    exe = os.path.basename(str(argv[0]).replace("\\", "/")).lower().removesuffix(".exe")
    if exe not in _SAFE_HELP_CLIS:
        return set()
    prefix: list[str] = [str(argv[0])]
    idx = 1
    if exe in {"python", "python3", "py"}:
        if len(argv) >= 3 and argv[1] == "-m" and argv[2] == "fractalpus":
            prefix = [str(argv[0]), "-m", "fractalpus"]
            idx = 3
        else:
            return set()
    while idx < len(argv) and len(prefix) < 6:
        tok = str(argv[idx])
        if tok.startswith("-") or _UUID_OR_LANE_RE.match(tok) or "{{" in tok:
            break
        prefix.append(tok)
        idx += 1
    raw_timeout = float(timeout_s)
    safe_timeout = raw_timeout if math.isfinite(raw_timeout) and raw_timeout > 0.0 else 15.0
    try:
        proc = subprocess.run(
            [*prefix, "--help"],
            cwd=str(cwd) if cwd is not None and cwd.is_dir() else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=safe_timeout,
            **windows_silent_subprocess_kwargs(),
        )
        help_text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(_HELP_FLAG_RE.findall(help_text))


def _repair_cli_argv_drift(
    argv: Sequence[str],
    *,
    haystack: str = "",
    repo_root: Path | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Deterministically repair known CLI flag/positional-arg drifts in ``argv``."""
    new_argv = [str(tok) for tok in argv]
    applied: list[dict[str, str]] = []
    if not new_argv:
        return new_argv, applied

    # 1. Bare positional UUID / lane_id after `bus retire` -> `--conversation-id <id>`
    for idx, tok in enumerate(new_argv):
        if tok == "retire" and idx > 0 and new_argv[idx - 1] == "bus":
            tail_tokens = new_argv[idx + 1 :]
            has_conv_flag = any(
                t in ("--conversation-id", "--cid")
                or t.startswith("--conversation-id=")
                or t.startswith("--cid=")
                for t in tail_tokens
            )
            if not has_conv_flag:
                for pos in range(idx + 1, len(new_argv)):
                    cand = new_argv[pos]
                    if cand.startswith("-"):
                        continue
                    if pos > idx + 1 and new_argv[pos - 1].startswith("-"):
                        continue
                    if _UUID_OR_LANE_RE.match(cand):
                        new_argv.insert(pos, "--conversation-id")
                        applied.append({"from": cand, "to": f"--conversation-id {cand}"})
                        break
            break

    # 2. Subcommand-scoped canonical flag drift replacements (e.g. `bus send --cid` -> `--to`)
    for (parent_cmd, sub_cmd), mapping in _SUBCOMMAND_FLAG_DRIFT_MAP.items():
        for idx in range(len(new_argv) - 1):
            if new_argv[idx] == parent_cmd and new_argv[idx + 1] == sub_cmd:
                if (parent_cmd, sub_cmd) == ("bus", "send"):
                    tail_tokens = new_argv[idx + 2 :]
                    # Preserve legacy `bus send --conversation-id ...` and `--msg ...` invocations.
                    if any(
                        t in ("--msg", "--conversation-id")
                        or t.startswith("--msg=")
                        or t.startswith("--conversation-id=")
                        for t in tail_tokens
                    ):
                        break
                rewrote_cid_to_to = False
                for pos in range(idx + 2, len(new_argv)):
                    tok = new_argv[pos]
                    for bad_flag, good_flag in mapping.items():
                        if tok == bad_flag:
                            new_argv[pos] = good_flag
                            applied.append({"from": bad_flag, "to": good_flag})
                            if (parent_cmd, sub_cmd) == ("bus", "send") and bad_flag == "--cid":
                                rewrote_cid_to_to = True
                        elif tok.startswith(f"{bad_flag}="):
                            new_argv[pos] = f"{good_flag}={tok.split('=', 1)[1]}"
                            applied.append({"from": bad_flag, "to": good_flag})
                            if (parent_cmd, sub_cmd) == ("bus", "send") and bad_flag == "--cid":
                                rewrote_cid_to_to = True
                if rewrote_cid_to_to:
                    has_kind = any(
                        t == "--kind" or t.startswith("--kind=") for t in new_argv[idx + 2 :]
                    )
                    if not has_kind:
                        new_argv.extend(["--kind", "STATUS"])
                        applied.append({"from": "", "to": "--kind STATUS"})
                break

    # 3. Validate against known CLI subcommands / `--help` when argparse flags an unrecognized option
    bad_flags = _UNRECOGNIZED_FLAG_RE.findall(haystack or "")
    if bad_flags and not applied:
        valid_subcommands: set[str] = set()
        if repo_root is not None:
            cli_path = Path(repo_root) / "fractalpus" / "cli.py"
            if cli_path.is_file():
                try:
                    from fractalpus.smartscripts.breakers import extract_cli_subcommands

                    valid_subcommands = set(extract_cli_subcommands(cli_path))
                except Exception:
                    valid_subcommands = set()
        help_flags = _extract_help_flags_for_argv(new_argv, cwd=repo_root)
        if help_flags:
            for bad_flag in bad_flags:
                matches = difflib.get_close_matches(bad_flag, sorted(help_flags), n=1, cutoff=0.6)
                if not matches:
                    continue
                replacement = matches[0]
                for pos, tok in enumerate(new_argv):
                    if tok == bad_flag:
                        new_argv[pos] = replacement
                        applied.append({"from": bad_flag, "to": replacement})
                    elif tok.startswith(f"{bad_flag}="):
                        new_argv[pos] = f"{replacement}={tok.split('=', 1)[1]}"
                        applied.append({"from": bad_flag, "to": replacement})
        elif valid_subcommands:
            for pos, tok in enumerate(new_argv):
                if pos > 0 and not tok.startswith("-") and tok not in valid_subcommands:
                    sub_matches = difflib.get_close_matches(tok, sorted(valid_subcommands), n=1, cutoff=0.75)
                    if sub_matches and tok in (haystack or ""):
                        new_argv[pos] = sub_matches[0]
                        applied.append({"from": tok, "to": sub_matches[0]})
                        break

    return new_argv, applied


def propose_cli_flag_drift_repair(
    failure_ctx: StepFailureContext,
    *,
    repo_root: Path | None = None,
    strategy_name: str = "deterministic_cli_flag_drift",
) -> RepairProposal | None:
    """Repair drifted CLI flags or bare positional UUIDs in shell/callable steps."""
    patched = copy.deepcopy(failure_ctx.failed_step)
    if not isinstance(patched.params, dict):
        return None
    haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}"
    argv = patched.params.get("argv")
    if isinstance(argv, list) and all(isinstance(a, str) for a in argv):
        repaired_argv, applied = _repair_cli_argv_drift(
            argv,
            haystack=haystack,
            repo_root=repo_root or failure_ctx.jit_root,
        )
        if applied and repaired_argv != argv:
            patched.params["argv"] = repaired_argv
            return RepairProposal(
                patched_step=patched,
                reason=f"Repaired CLI flag/positional drift ({len(applied)} rule(s))",
                patch_diff={
                    "params.argv": {"old": argv, "new": repaired_argv},
                    "cli_drift_repairs": applied,
                },
                repair_tokens_used=0,
                strategy_name=strategy_name,
            )
    return None


def propose_deterministic_repair(
    failure_ctx: StepFailureContext,
    *,
    flag_hints: dict[str, str] | None = None,
    strategy_name: str = "deterministic_repair",
) -> RepairProposal | None:
    """Shared deterministic 0-token repair helper for both shell and python_callable steps.

    Attempts, in order:
    1. Repair known CLI flag/positional-arg drift (bare UUID -> ``--conversation-id``, ``--cid`` -> ``--to``).
    2. Apply ``flag_hints`` to ``params['argv']`` or string/list-of-string params.
    3. Bump ``timeout_s`` on timeout-like errors (including ``exit_code == 124``).
    4. Bump ``retry_max`` (and ``retry_backoff_s``) on transient-like errors.
    """
    patched = copy.deepcopy(failure_ctx.failed_step)
    changes: dict[str, Any] = {}
    reasons: list[str] = []
    haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}"
    haystack_lower = haystack.lower()

    if isinstance(patched.params, dict) and isinstance(patched.params.get("argv"), list):
        repaired_argv, cli_applied = _repair_cli_argv_drift(
            patched.params["argv"],
            haystack=haystack,
            repo_root=failure_ctx.jit_root,
        )
        if cli_applied and repaired_argv != patched.params["argv"]:
            changes["params.argv"] = {"old": list(patched.params["argv"]), "new": repaired_argv}
            changes["cli_drift_repairs"] = cli_applied
            patched.params["argv"] = repaired_argv
            reasons.append(f"repaired CLI flag/positional drift ({len(cli_applied)} rule(s))")

    if flag_hints and isinstance(patched.params, dict):
        new_params, applied, param_diff = _apply_flag_hints_to_params(
            patched.params, flag_hints, haystack
        )
        if applied:
            patched.params = new_params
            changes.update(param_diff)
            changes["hints"] = applied
            reasons.append(f"repaired drifted flag(s) via flag_hints ({len(applied)} rule(s))")

    if failure_ctx.exit_code == 124 or any(hint in haystack_lower for hint in _TIMEOUT_HINTS):
        old_t = float(patched.timeout_s)
        safe_old_t = old_t if math.isfinite(old_t) and old_t >= 0.0 else 0.0
        if safe_old_t < _MAX_TIMEOUT_S:
            new_t = min(
                max(_MIN_ADAPTIVE_TIMEOUT_S, safe_old_t * 2.0, safe_old_t + 30.0),
                _MAX_TIMEOUT_S,
            )
            if new_t > safe_old_t or not math.isfinite(old_t) or old_t < 0.0:
                patched.timeout_s = new_t
                changes["timeout_s"] = {"old": safe_old_t, "new": new_t}
                reasons.append(f"bumped timeout_s from {safe_old_t} to {new_t}")

    if failure_ctx.exit_code in {124, 137} or any(hint in haystack_lower for hint in _TRANSIENT_HINTS):
        old_r = int(patched.retry_max)
        if old_r < _MAX_RETRY_MAX:
            new_r = min(old_r + 1, _MAX_RETRY_MAX)
            old_b = float(patched.retry_backoff_s)
            safe_old_b = max(0.0, old_b) if math.isfinite(old_b) else _MIN_RETRY_BACKOFF_S
            new_b = max(safe_old_b, _MIN_RETRY_BACKOFF_S)
            patched.retry_max = new_r
            patched.retry_backoff_s = new_b
            changes["retry_max"] = {"old": old_r, "new": new_r}
            changes["retry_backoff_s"] = {"old": safe_old_b, "new": new_b}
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
        if not argv[0].strip():
            return False, "shell step argv[0] must be a non-empty executable name"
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
        drift_resolver: Any = None,
    ) -> None:
        self.repair_callback = repair_callback
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.flag_hints: dict[str, str] = dict(flag_hints) if flag_hints else {}
        self.drift_resolver = drift_resolver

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
            raw_count = entry.get("consecutive_failures", 0)
            if isinstance(raw_count, bool) or not isinstance(raw_count, (int, float)):
                prior_count = 0
            else:
                prior_count = max(0, int(raw_count)) if math.isfinite(float(raw_count)) else 0
            count = prior_count + 1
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
        if failure_ctx.exit_code != 124 and not any(hint in haystack for hint in _TIMEOUT_HINTS):
            return None
        cur = float(failure_ctx.failed_step.timeout_s)
        safe_cur = cur if math.isfinite(cur) and cur >= 0.0 else 0.0
        if safe_cur >= _MAX_TIMEOUT_S:
            return None
        new_timeout = min(max(_MIN_ADAPTIVE_TIMEOUT_S, safe_cur * 2.0, safe_cur + 30.0), _MAX_TIMEOUT_S)
        patched = copy.deepcopy(failure_ctx.failed_step)
        patched.timeout_s = new_timeout
        return RepairProposal(
            patched_step=patched,
            reason=f"Bumped timeout_s from {safe_cur} to {new_timeout} after timeout error",
            patch_diff={"field": "timeout_s", "old": safe_cur, "new": new_timeout},
            repair_tokens_used=0,
            strategy_name="deterministic_timeout_bump",
        )

    def _propose_deterministic_retry_bump(
        self,
        failure_ctx: StepFailureContext,
    ) -> RepairProposal | None:
        haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}".lower()
        if failure_ctx.exit_code not in {124, 137} and not any(hint in haystack for hint in _TRANSIENT_HINTS):
            return None
        cur_retry = int(failure_ctx.failed_step.retry_max)
        if cur_retry >= _MAX_RETRY_MAX:
            return None
        new_retry = min(cur_retry + 1, _MAX_RETRY_MAX)
        cur_backoff = float(failure_ctx.failed_step.retry_backoff_s)
        safe_cur_backoff = max(0.0, cur_backoff) if math.isfinite(cur_backoff) else _MIN_RETRY_BACKOFF_S
        new_backoff = max(safe_cur_backoff, _MIN_RETRY_BACKOFF_S)
        patched = copy.deepcopy(failure_ctx.failed_step)
        patched.retry_max = new_retry
        patched.retry_backoff_s = new_backoff
        return RepairProposal(
            patched_step=patched,
            reason=f"Bumped retry_max from {cur_retry} to {new_retry} after transient error",
            patch_diff={
                "retry_max": {"old": cur_retry, "new": new_retry},
                "retry_backoff_s": {"old": safe_cur_backoff, "new": new_backoff},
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

    def _propose_cerebellum_anchor_repair(
        self,
        failure_ctx: StepFailureContext,
        manifest: SmartScriptManifest,
    ) -> RepairProposal | None:
        if self.drift_resolver is None:
            return None
        step = failure_ctx.failed_step
        step_modality_raw = str(step.modality or "").strip().lower()
        if step.step_kind != "gh_action" and step_modality_raw not in {
            "desktop",
            "browser",
            "ghost_hands",
        }:
            return None

        from fractalpus.smartscripts.trajectory_cerebellum import (
            BrowserAnchor,
            CompiledPlaybook,
            DesktopAnchor,
            DriftSignal,
            TrajectoryStep,
            is_tier_b_blocked_step,
        )

        step_params = step.params if isinstance(step.params, dict) else {}
        cereb_raw = step_params.get("cerebellum")
        cereb_meta = cereb_raw if isinstance(cereb_raw, dict) else {}

        cereb_modality = str(cereb_meta.get("modality") or "").strip().lower()
        browser_nested_raw = cereb_meta.get("browser_anchor")
        browser_nested = (
            browser_nested_raw if isinstance(browser_nested_raw, dict) else {}
        )
        desktop_nested_raw = cereb_meta.get("desktop_anchor")
        desktop_nested = (
            desktop_nested_raw if isinstance(desktop_nested_raw, dict) else {}
        )

        if cereb_modality in {"desktop", "browser"}:
            modality = cereb_modality
        elif step_modality_raw in {"desktop", "browser"}:
            modality = step_modality_raw
        elif any(
            k in browser_nested or k in cereb_meta or k in step_params
            for k in _BROWSER_DETECT_KEYS
        ):
            modality = "browser"
        else:
            modality = "desktop"

        nested_key = "browser_anchor" if modality == "browser" else "desktop_anchor"
        nested = browser_nested if modality == "browser" else desktop_nested

        def _pick(key: str, default: Any = None) -> tuple[bool, Any]:
            for src in (nested, cereb_meta, step_params):
                if key in src and src[key] is not None:
                    return True, src[key]
            return False, default

        sensitive_redacted = bool(
            cereb_meta.get(
                "sensitive_redacted",
                step_params.get("sensitive_redacted", False),
            )
        )

        _, raw_hamming = _pick("max_pixel_hamming", 8)
        max_pixel_hamming = (
            raw_hamming
            if isinstance(raw_hamming, int) and not isinstance(raw_hamming, bool)
            else 8
        )
        _, raw_pixel_hash = _pick("pixel_hash_anchor", "")
        pixel_hash_anchor = "" if sensitive_redacted else str(raw_pixel_hash or "")

        browser_anchor: Any = None
        desktop_anchor: Any = None
        if modality == "browser":
            found_css, css_val = _pick("css_selector", "")
            css_selector = str(css_val or "") if found_css else ""
            if not css_selector:
                found_sel, sel_val = _pick("selector", "")
                if found_sel and sel_val is not None:
                    css_selector = str(sel_val)
            _, url_pattern = _pick("url_pattern", "")
            _, ax_role = _pick("ax_role", "")
            _, ax_name = _pick("ax_name", "")
            _, data_testid = _pick("data_testid", "")
            _, dom_assertion_raw = _pick("dom_assertion", {})
            dom_assertion = (
                copy.deepcopy(dom_assertion_raw)
                if isinstance(dom_assertion_raw, dict)
                else {}
            )
            browser_anchor = BrowserAnchor(
                url_pattern=str(url_pattern or ""),
                css_selector=css_selector,
                ax_role=str(ax_role or ""),
                ax_name=str(ax_name or ""),
                data_testid=str(data_testid or ""),
                dom_assertion=dom_assertion,
                pixel_hash_anchor=pixel_hash_anchor,
                max_pixel_hamming=max_pixel_hamming,
            )
            expected_anchor = browser_anchor.to_dict()
        else:
            _, window_title_pattern = _pick("window_title_pattern", "")
            _, process_name = _pick("process_name", "")
            _, app_id = _pick("app_id", "")
            _, uia_automation_id = _pick("uia_automation_id", "")
            _, uia_name = _pick("uia_name", "")
            _, uia_control_type = _pick("uia_control_type", "")
            _, uia_path_raw = _pick("uia_path", [])
            uia_path = (
                [str(p) for p in uia_path_raw]
                if isinstance(uia_path_raw, (list, tuple))
                else []
            )
            _, roi_raw = _pick("roi_norm_milli", None)
            roi_norm_milli = _coerce_roi_norm_milli(roi_raw)
            desktop_anchor = DesktopAnchor(
                window_title_pattern=str(window_title_pattern or ""),
                process_name=str(process_name or ""),
                app_id=str(app_id or ""),
                uia_automation_id=str(uia_automation_id or ""),
                uia_name=str(uia_name or ""),
                uia_control_type=str(uia_control_type or ""),
                uia_path=uia_path,
                pixel_hash_anchor=pixel_hash_anchor,
                roi_norm_milli=roi_norm_milli,
                max_pixel_hamming=max_pixel_hamming,
            )
            expected_anchor = desktop_anchor.to_dict()

        err_haystack = f"{failure_ctx.error_message}\n{failure_ctx.stderr}".lower()
        if failure_ctx.postcondition_violations:
            drift_kind = "postcondition_mismatch"
        elif any(
            h in err_haystack
            for h in ("pixel", "hamming", "dhash", "visual delta", "pixel_hash")
        ):
            drift_kind = "pixel_hash_delta"
        elif any(h in err_haystack for h in _TIMEOUT_HINTS):
            drift_kind = "timeout"
        elif modality == "browser" and any(
            h in err_haystack
            for h in ("url_mismatch", "url mismatch", "wrong url", "unexpected url")
        ):
            drift_kind = "url_mismatch"
        elif modality == "desktop" and any(
            h in err_haystack
            for h in (
                "window_mismatch",
                "window mismatch",
                "wrong window",
                "window not found",
                "focus",
            )
        ):
            drift_kind = "window_mismatch"
        elif modality == "browser" and any(
            h in err_haystack
            for h in (
                "selector",
                "element not found",
                "no such element",
                "missing_selector",
                "dom",
                "locator",
            )
        ):
            drift_kind = "missing_selector"
        elif modality == "desktop" and any(
            h in err_haystack
            for h in (
                "uia",
                "automation_id",
                "automationid",
                "missing_uia",
                "control not found",
                "node not found",
            )
        ):
            drift_kind = "missing_uia_node"
        else:
            drift_kind = "execution_error"

        if drift_kind not in _VALID_DRIFT_KINDS:
            drift_kind = "execution_error"

        if sensitive_redacted:
            traj_step_params: dict[str, Any] = {}
            observed_state: dict[str, Any] = {
                "exit_code": failure_ctx.exit_code,
                "sensitive_redacted": True,
                "postcondition_violation_count": len(
                    failure_ctx.postcondition_violations
                ),
            }
            signal_reason = f"drift detected ({drift_kind}); payload redacted"
            signal_violations: list[str] = []
        else:
            traj_step_params = {
                k: copy.deepcopy(v)
                for k, v in step_params.items()
                if k != "cerebellum"
            }
            observed_state = {
                "exit_code": failure_ctx.exit_code,
                "error_message": str(failure_ctx.error_message or ""),
                "stderr": str(failure_ctx.stderr or ""),
                "stdout": str(failure_ctx.stdout or ""),
                "resolved_params": (
                    copy.deepcopy(failure_ctx.resolved_params)
                    if isinstance(failure_ctx.resolved_params, dict)
                    else {}
                ),
            }
            signal_reason = str(
                failure_ctx.error_message
                or failure_ctx.stderr
                or f"drift detected ({drift_kind})"
            )
            signal_violations = list(failure_ctx.postcondition_violations)

        traj_step = TrajectoryStep(
            step_index=failure_ctx.failed_step_index,
            modality=modality,
            action=step.action,
            params=traj_step_params,
            desktop_anchor=desktop_anchor,
            browser_anchor=browser_anchor,
            sensitive_redacted=sensitive_redacted,
        )
        proxy_playbook = CompiledPlaybook(
            playbook_id=manifest.skill_id,
            workflow_name=manifest.workflow_name,
            version=int(manifest.version),
            parent_version=manifest.parent_version,
            steps=[traj_step],
            source_trajectory_ids=list(manifest.source_trajectory_ids),
            provenance=manifest.provenance,
        )
        signal = DriftSignal(
            playbook_id=manifest.skill_id,
            playbook_version=int(manifest.version),
            step_index=failure_ctx.failed_step_index,
            modality=modality,
            drift_kind=drift_kind,
            reason=signal_reason,
            expected_anchor=expected_anchor,
            observed_state=observed_state,
            postcondition_violations=signal_violations,
            detected_at_utc=_utc_now_iso(),
        )

        resolution = self.drift_resolver(signal, traj_step, proxy_playbook)
        if (
            resolution is None
            or not getattr(resolution, "resolved", False)
            or getattr(resolution, "patched_step", None) is None
        ):
            return None

        blocked, _ = is_tier_b_blocked_step(resolution.patched_step)
        if blocked:
            return None

        patched = copy.deepcopy(step)
        if not isinstance(patched.params, dict):
            patched.params = {}
        patched_cereb = copy.deepcopy(cereb_meta)
        patched_cereb["modality"] = modality

        resolved_anchor = (
            resolution.patched_step.browser_anchor
            if modality == "browser"
            else resolution.patched_step.desktop_anchor
        )
        if resolved_anchor is not None:
            new_anchor_dict = resolved_anchor.to_dict()
            if sensitive_redacted:
                new_anchor_dict["pixel_hash_anchor"] = ""
            patched_cereb[nested_key] = copy.deepcopy(new_anchor_dict)
            for key, val in new_anchor_dict.items():
                if key in cereb_meta:
                    patched_cereb[key] = copy.deepcopy(val)
            if (
                modality == "browser"
                and "selector" in cereb_meta
                and "css_selector" in new_anchor_dict
            ):
                patched_cereb["selector"] = new_anchor_dict["css_selector"]
            if sensitive_redacted and "pixel_hash_anchor" in patched_cereb:
                patched_cereb["pixel_hash_anchor"] = ""

            for key, val in new_anchor_dict.items():
                if key in patched.params:
                    patched.params[key] = copy.deepcopy(val)
            if (
                modality == "browser"
                and "selector" in patched.params
                and "css_selector" in new_anchor_dict
            ):
                patched.params["selector"] = new_anchor_dict["css_selector"]
            if sensitive_redacted and "pixel_hash_anchor" in patched.params:
                patched.params["pixel_hash_anchor"] = ""

        patched.params["cerebellum"] = patched_cereb
        if resolution.patched_step.action != traj_step.action:
            patched.action = resolution.patched_step.action

        raw_diff = getattr(resolution, "patch_diff", None)
        patch_diff: dict[str, Any] = (
            copy.deepcopy(raw_diff) if isinstance(raw_diff, dict) else {}
        )
        patch_diff.update(
            {
                "drift_kind": drift_kind,
                "resolver_name": str(getattr(resolution, "resolver_name", "") or ""),
                "resolver_kind": str(getattr(resolution, "resolver_kind", "") or ""),
                "model_id": str(getattr(resolution, "model_id", "") or ""),
                "jev_call_id": str(getattr(resolution, "jev_call_id", "") or ""),
                "jev_receipt_sha256": str(
                    getattr(resolution, "jev_receipt_sha256", "") or ""
                ),
                "estimated_cost_usd": float(
                    getattr(resolution, "estimated_cost_usd", 0.0) or 0.0
                ),
                "latency_ms": float(getattr(resolution, "latency_ms", 0.0) or 0.0),
            }
        )

        reason = str(getattr(resolution, "reason", "") or "").strip()
        if not reason:
            resolver_label = patch_diff["resolver_name"] or "drift_resolver"
            reason = (
                f"Repaired {modality} anchor after {drift_kind} via {resolver_label}"
            )

        return RepairProposal(
            patched_step=patched,
            reason=reason,
            patch_diff=patch_diff,
            repair_tokens_used=int(getattr(resolution, "tokens_used", 0) or 0),
            strategy_name="hosted_jev_vision_drift_repair",
        )

    def _propose_repair(
        self,
        failure_ctx: StepFailureContext,
        manifest: SmartScriptManifest,
    ) -> tuple[RepairProposal | None, str]:
        for strategy_fn in (
            propose_cli_flag_drift_repair,
            self._propose_deterministic_flag_hint,
            self._propose_deterministic_timeout_bump,
            self._propose_deterministic_retry_bump,
        ):
            proposal = strategy_fn(failure_ctx)
            if proposal is not None:
                return proposal, ""

        try:
            proposal = self._propose_cerebellum_anchor_repair(failure_ctx, manifest)
        except Exception as exc:
            return None, f"cerebellum_drift_resolver raised {type(exc).__name__}: {exc}"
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

    def heal_playbook_drift(
        self,
        playbook: Any,
        inputs: Mapping[str, Any],
        *,
        step_executor: Any,
        drift_resolver: Any = None,
        out_dir: Path | str | None = None,
        playbook_registry: Any = None,
        system1_judge: Any = None,
        system2_escalator: Any = None,
    ) -> tuple[Any, Any, Any]:
        """Replay a CompiledPlaybook with automatic drift healing and optional persistence."""
        from fractalpus.smartscripts.trajectory_cerebellum import (
            ProceduralCerebellumEngine,
        )

        engine = ProceduralCerebellumEngine(
            default_drift_resolver=drift_resolver or self.drift_resolver,
            playbook_registry=playbook_registry,
            system1_judge=system1_judge,
            system2_escalator=system2_escalator,
        )
        receipt, updated_playbook, heal_receipt = engine.replay(
            playbook,
            inputs,
            step_executor=step_executor,
            auto_heal=True,
            playbook_registry=playbook_registry,
            system1_judge=system1_judge,
            system2_escalator=system2_escalator,
        )

        if out_dir is not None:
            playbook_id = str(getattr(updated_playbook, "playbook_id", "") or "")
            if (
                not playbook_id
                or "/" in playbook_id
                or "\\" in playbook_id
                or ".." in playbook_id
            ):
                raise ValueError(
                    f"Invalid playbook_id for persistence: {playbook_id!r}"
                )
            playbook_dir = Path(out_dir) / playbook_id
            new_version = int(updated_playbook.version)
            if heal_receipt is not None and bool(getattr(receipt, "verified", False)):
                playbook_dir.mkdir(parents=True, exist_ok=True)
                active_file = f"v{new_version}.playbook.json"
                updated_playbook.save(playbook_dir / active_file)

                active_path = playbook_dir / "active_playbook.json"
                prior_active: dict[str, Any] = {}
                if active_path.exists():
                    try:
                        loaded = json.loads(active_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            prior_active = loaded
                    except (OSError, json.JSONDecodeError):
                        prior_active = {}

                version_set: set[int] = {int(playbook.version), new_version}
                prior_versions_raw = prior_active.get("versions")
                if isinstance(prior_versions_raw, list):
                    for v in prior_versions_raw:
                        if type(v) is int:
                            version_set.add(v)
                        elif isinstance(v, dict) and type(v.get("version")) is int:
                            version_set.add(v["version"])
                raw_active = prior_active.get("active_version")
                if type(raw_active) is int:
                    version_set.add(raw_active)
                versions: list[int] = sorted(version_set)

                prior_history_raw = prior_active.get("history")
                history: list[dict[str, Any]] = (
                    [dict(e) for e in prior_history_raw if isinstance(e, dict)]
                    if isinstance(prior_history_raw, list)
                    else []
                )

                active_sha256 = str(
                    getattr(updated_playbook, "playbook_sha256", "") or ""
                )
                now_utc = _utc_now_iso()
                previous_version = prior_active.get("active_version")
                if previous_version is None:
                    previous_version = int(playbook.version)

                heal_history_entry: dict[str, Any] = {
                    "version": new_version,
                    "parent_version": int(playbook.version),
                    "playbook_sha256": active_sha256,
                    "filename": active_file,
                    "reason": "healed",
                    "timestamp_utc": now_utc,
                    "event": "heal",
                    "old_version": int(
                        getattr(heal_receipt, "old_version", playbook.version)
                    ),
                    "new_version": new_version,
                    "old_playbook_sha256": str(
                        getattr(heal_receipt, "old_playbook_sha256", "") or ""
                    ),
                    "new_playbook_sha256": str(
                        getattr(heal_receipt, "new_playbook_sha256", active_sha256)
                        or ""
                    ),
                    "drift_kind": str(getattr(heal_receipt, "drift_kind", "") or ""),
                    "resolver_name": str(
                        getattr(heal_receipt, "resolver_name", "") or ""
                    ),
                    "resolver_kind": str(
                        getattr(heal_receipt, "resolver_kind", "") or ""
                    ),
                    "model_id": str(getattr(heal_receipt, "model_id", "") or ""),
                    "heal_id": str(getattr(heal_receipt, "heal_id", "") or ""),
                }
                history.append(heal_history_entry)

                active_payload: dict[str, Any] = {
                    "playbook_id": playbook_id,
                    "workflow_name": str(
                        getattr(updated_playbook, "workflow_name", "") or ""
                    ),
                    "active_version": new_version,
                    "previous_version": previous_version,
                    "active_filename": active_file,
                    "active_file": active_file,
                    "active_sha256": active_sha256,
                    "versions": versions,
                    "history": history,
                    "updated_utc": now_utc,
                }
                _write_json_atomic(active_path, active_payload)

                self._reset_health(playbook_dir, playbook_id, new_version)
                old_version = int(playbook.version)
                if old_version != new_version:
                    health_file = _health_path(playbook_dir)
                    if health_file.exists():
                        health_data = _load_health(playbook_dir, playbook_id)
                        if str(old_version) in health_data.get("versions", {}):
                            self._reset_health(playbook_dir, playbook_id, old_version)
            elif not bool(getattr(receipt, "verified", False)):
                self._record_failure(
                    playbook_dir,
                    playbook_id,
                    new_version,
                    str(
                        getattr(receipt, "error_message", "")
                        or "playbook_drift_heal_failed"
                    ),
                )

        return (receipt, updated_playbook, heal_receipt)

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
            if _step_index_or_default(st, idx) == failure_ctx.failed_step_index:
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

        for offset, step in enumerate(candidate_steps[target_pos:]):
            step_idx = _step_index_or_default(step, target_pos + offset)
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
                            "step_index": step_idx,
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
                msg = f"template_render_failed at step {step_idx}: {exc}"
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
            if failure_ctx.jit_root is not None:
                context["jit_root"] = failure_ctx.jit_root
            step_res = runtime.execute_step(
                step, resolved_params, context, health_target=(skill_dir, manifest.version),
            )
            if isinstance(step_res, dict) and step_res.get("health_veto"):
                return HealResult(healed=False, error_message=step_res["health_veto"], tokens_used=total_tokens)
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
                        or f"step {step_idx} failed with exit_code={step_res.get('exit_code')}"
                    )
                else:
                    err_msg = f"step {step_idx} failed during heal re-execution"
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

        if not any(
            isinstance(output, dict)
            and "baseline_tokens" in output
            and not output.get("skipped")
            and bool(output.get("succeeded", False))
            for output in step_outputs
        ):
            return HealResult(healed=False, error_message="no_live_steps_executed", tokens_used=total_tokens)

        # Activation replaces active.json, so serialize minting + health reset +
        # capability index refresh together under `_health_lock`.
        with _health_lock(skill_dir):
            state, _, _ = _health_snapshot(skill_dir, manifest.version)
            if state not in ("healthy", "degraded", "cooling"):
                return HealResult(healed=False, error_message=f"health_{state}", tokens_used=total_tokens)
            new_manifest, new_script_path, new_manifest_path = mint_patched_version(
                manifest,
                candidate_steps,
                out_dir=runtime.store.store_dir,
                heal_reason=proposal.reason,
                heal_patch=proposal.patch_diff,
            )
            now_iso = _utc_now_iso()
            health = _load_health(skill_dir, manifest.skill_id)
            health.update(
                {
                    "skill_id": manifest.skill_id,
                    "version": int(new_manifest.version),
                    "health_state": "healthy",
                    "degraded": False,
                    "consecutive_failures": 0,
                    "transient_failures": 0,
                    "structural_failures": 0,
                    "cooling_until_utc": "",
                    "half_open_probe": False,
                    "last_recovery_utc": now_iso,
                }
            )
            for ver_key in (str(manifest.version), str(new_manifest.version)):
                existing_entry = health["versions"].get(ver_key)
                if not isinstance(existing_entry, dict):
                    existing_entry = {}
                existing_entry["consecutive_failures"] = 0
                existing_entry["degraded"] = False
                existing_entry.setdefault("last_failure_utc", "")
                existing_entry.setdefault("last_error", "")
                health["versions"][ver_key] = existing_entry
            _save_health_atomic(skill_dir, health)

            active_path = skill_dir / "active.json"
            if active_path.is_file():
                try:
                    active_data = json.loads(active_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    active_data = {"skill_id": manifest.skill_id}
                if not isinstance(active_data, dict):
                    active_data = {"skill_id": manifest.skill_id}
                active_data["active_version"] = int(new_manifest.version)
                active_data["health_state"] = "healthy"
                active_data["degraded"] = False
                active_data["consecutive_failures"] = 0
                _write_json_atomic(active_path, active_data)

            # Clear mutable out-of-seal degraded flags on v1.manifest.json so doctor agrees.
            v1_manifest_path = skill_dir / "v1.manifest.json"
            if v1_manifest_path.is_file() and v1_manifest_path != new_manifest_path:
                try:
                    v1_raw = json.loads(v1_manifest_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(v1_raw, dict)
                        and (not v1_raw.get("skill_id") or str(v1_raw["skill_id"]) == manifest.skill_id)
                        and (v1_raw.get("degraded") is not False or v1_raw.get("consecutive_failures") != 0)
                    ):
                        v1_raw["degraded"] = False
                        v1_raw["consecutive_failures"] = 0
                        _write_json_atomic(v1_manifest_path, v1_raw)
                except (OSError, ValueError, UnicodeDecodeError):
                    pass

            try:
                refresh_capability_index(runtime.store.store_dir)
            except Exception:
                pass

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


_DEFAULT_STORE_DIR = ".ops/smartscripts"


def _dedupe_cli_argv(argv: Sequence[str]) -> list[str]:
    """Deduplicate forwarded single-value and toggle CLI flags before argparse.

    Preserves repeatable flags (--input, --flag-hint) and positional arguments.
    For --store-dir, preserves an explicit non-default value if a later token
    is the default '.ops/smartscripts' appended by __main__._cmd_heal.
    For --jev / --no-jev, last flag wins.
    """
    single_value_flags = {"--store-dir", "--sandbox", "--version"}
    bool_flags = {"--json", "--dry-run"}
    repeatable_flags = {"--input", "--flag-hint"}

    positionals: list[str] = []
    repeatable_tokens: list[str] = []
    single_values: dict[str, str] = {}
    seen_bools: dict[str, bool] = {}
    jev_token: str | None = None

    items = list(argv)
    i = 0
    while i < len(items):
        tok = items[i]
        if tok == "--":
            positionals.extend(items[i:])
            break

        matched_single = False
        for flag in single_value_flags:
            if tok == flag and i + 1 < len(items):
                val = items[i + 1]
                i += 2
                if (
                    flag == "--store-dir"
                    and flag in single_values
                    and single_values[flag] != _DEFAULT_STORE_DIR
                    and val == _DEFAULT_STORE_DIR
                ):
                    pass
                else:
                    single_values[flag] = val
                matched_single = True
                break
            prefix = f"{flag}="
            if tok.startswith(prefix):
                val = tok[len(prefix) :]
                i += 1
                if (
                    flag == "--store-dir"
                    and flag in single_values
                    and single_values[flag] != _DEFAULT_STORE_DIR
                    and val == _DEFAULT_STORE_DIR
                ):
                    pass
                else:
                    single_values[flag] = val
                matched_single = True
                break
        if matched_single:
            continue

        matched_repeat = False
        for flag in repeatable_flags:
            if tok == flag and i + 1 < len(items):
                repeatable_tokens.extend([tok, items[i + 1]])
                i += 2
                matched_repeat = True
                break
            if tok.startswith(f"{flag}="):
                repeatable_tokens.append(tok)
                i += 1
                matched_repeat = True
                break
        if matched_repeat:
            continue

        if tok in bool_flags:
            seen_bools[tok] = True
            i += 1
            continue

        if tok in {"--jev", "--no-jev"}:
            jev_token = tok
            i += 1
            continue

        positionals.append(tok)
        i += 1

    result: list[str] = list(positionals)
    for flag in ("--store-dir", "--sandbox", "--version"):
        if flag in single_values:
            result.extend([flag, single_values[flag]])
    result.extend(repeatable_tokens)
    if jev_token is not None:
        result.append(jev_token)
    for flag in ("--dry-run", "--json"):
        if seen_bools.get(flag):
            result.append(flag)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

    parser = argparse.ArgumentParser(
        prog="fractalpus smartscripts healer",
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
        "--jev",
        action="store_true",
        dest="jev",
        default=True,
        help="Enable hosted Jev vision drift resolver (default: enabled).",
    )
    parser.add_argument(
        "--no-jev",
        action="store_false",
        dest="jev",
        help="Disable hosted Jev vision drift resolver.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run without mutating or auto-healing the skill.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(_dedupe_cli_argv(raw_argv))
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
            args.store_dir if args.store_dir is not None else _DEFAULT_STORE_DIR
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

    drift_resolver: Any = None
    if args.jev:
        try:
            drift_resolver = build_hosted_jev_drift_resolver()
        except Exception as exc:
            drift_resolver = None
            if not args.json:
                print(
                    f"warning: hosted Jev drift resolver unavailable ({type(exc).__name__}: {exc})",
                    file=sys.stderr,
                )

    engine = SelfHealingEngine(
        flag_hints=merged_hints,
        repair_callback=repair_callback,
        drift_resolver=drift_resolver,
    )
    runtime = SmartScriptRuntime(store_dir=resolved_store_dir, healer=engine)
    try:
        receipt = runtime.run(
            args.skill_id,
            inputs,
            version=args.version,
            auto_heal=not args.dry_run,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, KeyError, ValueError) as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "skill_id": args.skill_id,
                        "dry_run": bool(args.dry_run),
                        "healed": False,
                        "success": False,
                        "status": "not_found",
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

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
