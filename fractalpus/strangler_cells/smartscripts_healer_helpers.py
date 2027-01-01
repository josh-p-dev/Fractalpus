"""Pure health-state, atomic I/O, CLI drift-repair, and argument-parsing helpers
extracted from ``fractalpus.smartscripts.healer`` (HK-3 #9294).

Pure Python 3.10+ stdlib implementation (plus ``fractalpus.subprocess_utils``)
with zero circular imports into ``fractalpus.smartscripts.healer``.
"""

from __future__ import annotations

import copy
import difflib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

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

_HEALTH_LOCKS_GUARD = threading.Lock()
_HEALTH_LOCKS: dict[str, threading.Lock] = {}
_HEALTH_VETO_STATES: frozenset[str] = frozenset({"retired", "quarantined"})
_HEALTH_DEGRADED_STATES: frozenset[str] = frozenset({"degraded", "quarantined", "retired"})
DEFAULT_FAILURE_TAIL_LIMIT: int = 800
_DEFAULT_STORE_DIR = ".ops/smartscripts"


# ---------------------------------------------------------------------------
# Sidecar health.json locking, snapshot, and atomic JSON helpers
# ---------------------------------------------------------------------------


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
    skill_dir: Path,
    version: int | None = None,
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
    if (
        isinstance(value, (list, tuple))
        and len(value) == 4
        and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
    ):
        return (value[0], value[1], value[2], value[3])
    return None


def _merge_outputs(step_outputs: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for entry in step_outputs:
        if not isinstance(entry, dict):
            continue
        out = entry.get("outputs")
        if isinstance(out, dict):
            merged.update(copy.deepcopy(out))
    return merged


# ---------------------------------------------------------------------------
# Deterministic CLI flag/argv drift repair helpers
# ---------------------------------------------------------------------------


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
            check=False,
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
                or t.startswith(("--conversation-id=", "--cid="))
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
                        or t.startswith(("--msg=", "--conversation-id="))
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


# ---------------------------------------------------------------------------
# CLI argument parsing & deduplication helpers
# ---------------------------------------------------------------------------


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
