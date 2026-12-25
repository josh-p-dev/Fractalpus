#!/usr/bin/env python3
"""Speculative parallel branch race & live topology race harness (v2).

Unifies the lightweight speculative command racer with the 3-way isolated
git-worktree live engineering race harness:
  - Backward-compatible CLI/API: ``CandidateSpec``, ``CandidateResult``,
    ``parse_candidate_spec``, ``run_candidate``, ``run_race``, ``build_parser``,
    ``main``.
  - Fixed ``::`` pytest node-ID parsing in ``parse_candidate_spec``.
  - Structured ``SpeculativeRaceManifestV1`` manifest execution (``--manifest``).
  - ``--cancel-on-first-pass`` killing losing process trees by exact PID and
    cleaning managed loser worktrees atomically.
  - ``S*`` distinguishing-input tie-breaker for divergent passing candidates.
  - 4-gate autonomous winner promotion emitting ``RaceVerdictV1`` persisted
    atomically via ``fractalpus.storage_io.atomic_write_json``.
  - Live topology race primitives merged from ``scripts/live_topology_race.py``:
    ``CONTESTANTS``, ``VALID_EVIDENCE_MODES``, ``CostBreakdown``,
    ``AcceptanceResult``, ``ContestantResult``, ``rotated_order``,
    ``make_anonymized_patch_id``, ``create_isolated_worktree``,
    ``get_diff_summary``, ``parse_pytest_results``, ``run_blind_acceptance``,
    ``_build_report``, ``format_text_summary``, ``run_live_race``,
    ``build_live_parser``, ``live_main``.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Sequence

try:
    from scripts._sibling_loader import load_sibling_module as _load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = importlib.util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module

try:
    from fractalpus import storage_io  # noqa: E402
except ImportError:
    storage_io = _load_sibling_module(  # type: ignore[assignment]
        "storage_io",
        base_dir=Path(__file__).resolve().parents[1] / "fractalpus",
        cache_name="fractalpus.storage_io",
    )

try:
    from fractalpus.frontier import patch_tournament as _frontier_patch_tournament  # noqa: E402
except ImportError:
    _pt_dir = Path(__file__).resolve().parents[1] / "fractalpus" / "frontier"
    if (_pt_dir / "patch_tournament.py").is_file():
        _frontier_patch_tournament = _load_sibling_module(  # type: ignore[assignment]
            "patch_tournament",
            base_dir=_pt_dir,
            cache_name="fractalpus.frontier.patch_tournament",
        )
    else:
        _frontier_patch_tournament = None  # type: ignore[assignment]

try:
    from fractalpus.frontier import wave_planner as _frontier_wave_planner  # noqa: E402
except ImportError:
    _frontier_wave_planner = None  # type: ignore[assignment]


def _load_frontier_tournament_cli() -> Any:
    try:
        return importlib.import_module("scripts.frontier_tournament")
    except ImportError:
        return _load_sibling_module(
            "frontier_tournament",
            cache_name="scripts.frontier_tournament",
        )


def run_frontier_plan(*args: Any, **kwargs: Any) -> Any:
    """Facade forwarding to ``fractalpus.frontier.wave_planner.plan_wave``."""
    wp = _frontier_wave_planner
    if wp is None:
        try:
            wp = importlib.import_module("fractalpus.frontier.wave_planner")
        except ImportError as exc:
            raise RuntimeError("fractalpus.frontier.wave_planner is unavailable") from exc
    return wp.plan_wave(*args, **kwargs)


def run_frontier_patch_tournament(*args: Any, **kwargs: Any) -> Any:
    """Facade forwarding to ``fractalpus.frontier.patch_tournament.run_patch_tournament``."""
    pt = _frontier_patch_tournament
    if pt is None:
        try:
            pt = importlib.import_module("fractalpus.frontier.patch_tournament")
        except ImportError as exc:
            raise RuntimeError("fractalpus.frontier.patch_tournament is unavailable") from exc
    return pt.run_patch_tournament(*args, **kwargs)


def dispatch_frontier_cli(argv: Sequence[str]) -> int:
    """Dispatch ``frontier`` subcommands to ``scripts/frontier_tournament.py``."""
    return int(_load_frontier_tournament_cli().main(list(argv)))

TAIL_CHARS = 2000

CONTESTANTS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_dag_successor",
    "heterarchy",
)

VALID_EVIDENCE_MODES: frozenset[str] = frozenset({"live", "simulated", "incomplete", "failed"})

_PYTEST_LINE_RE = re.compile(
    r"^(?P<node>[^\s]+::[^\s]+)\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b",
    re.MULTILINE,
)

_ORACLE_SCRIPT_EXTS: frozenset[str] = frozenset({".py", ".sh", ".ps1", ".bat", ".cmd"})

_SCRUBBED_ENV_ALLOWLIST: frozenset[str] = frozenset({
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PATHEXT",
    "WINDIR",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "SYSTEMDRIVE",
})

_DENIED_ENV_SUFFIXES: tuple[str, ...] = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_DENIED_ENV_PREFIXES: tuple[str, ...] = (
    "FRACTALPUS_",
    "GEMINI_",
    "OPENAI_",
    "ANTHROPIC_",
    "AWS_",
    "GH_",
    "GITHUB_",
)


# ---------------------------------------------------------------------------
# Speculative race data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CandidateSpec:
    name: str
    cwd: str
    command: str
    worktree_path: str | None = None
    branch: str | None = None
    managed_worktree: bool = False


@dataclass(frozen=True)
class CandidateResult:
    name: str
    cwd: str
    command: str
    candidate_rc: int | None
    candidate_elapsed_s: float
    candidate_timed_out: bool
    candidate_stdout_tail: str
    candidate_stderr_tail: str
    oracle_command: str | None
    oracle_rc: int | None
    oracle_elapsed_s: float
    oracle_timed_out: bool
    oracle_stdout_tail: str
    oracle_stderr_tail: str
    total_elapsed_s: float
    passed: bool
    cancelled: bool = False
    cancel_reason: str = ""
    pid: int | None = None
    oracle_isolated: bool = False
    oracle_isolation_mode: str = "none"
    oracle_tampered: bool = False
    oracle_pre_sha256: dict[str, str] = field(default_factory=dict)
    oracle_post_sha256: dict[str, str] = field(default_factory=dict)


def _tail(value: str | bytes | None, limit: int = TAIL_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = value
    if len(text) <= limit:
        return text
    return text[-limit:]


def parse_candidate_spec(raw: str) -> CandidateSpec:
    """Parse ``name::cmd`` or ``name::cwd::cmd`` into a :class:`CandidateSpec`.

    Handles pytest node IDs containing ``::`` such as
    ``name::pytest tests/foo.py::test_bar`` without mis-treating the command
    prefix as ``cwd``.
    """
    parts = raw.split("::", 2)
    if len(parts) == 2:
        name, command = parts
        cwd = str(Path.cwd())
    elif len(parts) == 3:
        cand_name, maybe_cwd, rest_cmd = parts
        maybe_cwd_stripped = maybe_cwd.strip()
        if not maybe_cwd_stripped:
            raise ValueError(
                f"Invalid --candidate spec {raw!r}: cwd must be non-empty."
            )
        if Path(maybe_cwd_stripped).is_dir() or not any(ch.isspace() for ch in maybe_cwd_stripped):
            name, cwd, command = cand_name, maybe_cwd_stripped, rest_cmd
        else:
            # Middle segment contains whitespace (e.g. 'pytest tests/foo.py::test_bar')
            name, command = raw.split("::", 1)
            cwd = str(Path.cwd())
    else:
        raise ValueError(
            f"Invalid --candidate spec {raw!r}: expected 'name::cmd' or 'name::cwd::cmd'."
        )

    name = name.strip()
    cwd = cwd.strip()
    command = command.strip()

    if not name:
        raise ValueError(f"Invalid --candidate spec {raw!r}: name must be non-empty.")
    if not command:
        raise ValueError(f"Invalid --candidate spec {raw!r}: command must be non-empty.")
    if not cwd or not Path(cwd).is_dir():
        raise ValueError(
            f"Invalid --candidate spec {raw!r}: cwd does not exist or is not a directory: {cwd!r}."
        )

    return CandidateSpec(name=name, cwd=str(Path(cwd).resolve()), command=command)


# ---------------------------------------------------------------------------
# Security helpers: oracle requirement, command validation, env scrubbing,
# and oracle file isolation (DEF-RG-01, DEF-RG-02, DEF-RG-03)
# ---------------------------------------------------------------------------

def _has_oracle_command(oracle_command: str | None) -> bool:
    """Return True iff ``oracle_command`` is a non-empty string."""
    return isinstance(oracle_command, str) and bool(oracle_command.strip())


def _is_denied_env_key(key: str) -> bool:
    upper = key.upper()
    return upper.endswith(_DENIED_ENV_SUFFIXES) or upper.startswith(_DENIED_ENV_PREFIXES)


def _build_scrubbed_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment stripped of secrets."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in _SCRUBBED_ENV_ALLOWLIST and not _is_denied_env_key(key):
            env[key] = value
    if extra_env:
        for key, value in extra_env.items():
            if not _is_denied_env_key(key):
                env[key] = value
    return env


def _validate_command_string(command: str) -> None:
    """Reject empty commands, control chars, unclosed quotes, and shell metacharacters."""
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    if "\r" in command or "\n" in command or "\x00" in command:
        raise ValueError("command must not contain newlines or null bytes")

    in_single = False
    in_double = False
    length = len(command)
    i = 0
    while i < length:
        ch = command[i]
        nxt = command[i + 1] if (i + 1) < length else ""

        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == '"':
                bs_count = 0
                j = i - 1
                while j >= 0 and command[j] == "\\":
                    bs_count += 1
                    j -= 1
                if bs_count % 2 == 0:
                    in_double = False
            elif ch == "`":
                raise ValueError("shell metacharacter '`' is forbidden inside double quotes")
            elif ch == "$" and nxt == "(":
                raise ValueError("shell metacharacter '$(' is forbidden inside double quotes")
            i += 1
            continue

        # Outside quotes: treat '\' as a literal path separator (Windows-safe).
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "&" and nxt == "&":
            raise ValueError("shell metacharacter '&&' is forbidden outside quotes")
        elif ch == "|" and nxt == "|":
            raise ValueError("shell metacharacter '||' is forbidden outside quotes")
        elif ch in (";", "|", ">", "<", "`"):
            raise ValueError(f"shell metacharacter {ch!r} is forbidden outside quotes")
        elif ch == "$" and nxt == "(":
            raise ValueError("shell metacharacter '$(' is forbidden outside quotes")
        i += 1

    if in_single or in_double:
        raise ValueError("unclosed quote in command string")


def _strip_windows_token_quotes(token: str) -> str:
    """Strip outer matching quotes left by ``shlex.split(..., posix=False)`` on Windows."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        inner = token[1:-1]
        if token[0] == '"':
            inner = inner.replace('\\"', '"')
        return inner
    if "=" in token:
        key, val = token.split("=", 1)
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            inner = val[1:-1]
            if val[0] == '"':
                inner = inner.replace('\\"', '"')
            return f"{key}={inner}"
    return token


def _parse_command_argv(command: str) -> list[str]:
    """Validate and split a command string into an argv list for ``shell=False``."""
    _validate_command_string(command)
    argv = shlex.split(command, posix=(os.name != "nt"))
    if os.name == "nt":
        argv = [_strip_windows_token_quotes(tok) for tok in argv]
    if not argv or not argv[0]:
        raise ValueError("command parsed to empty argv")
    return argv


def _is_within(child: Path, parent: Path) -> bool:
    """Return True iff ``child`` resolves inside (or equal to) ``parent``."""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _resolve_existing_file(token: str, candidate_cwd: str | None) -> Path | None:
    """Resolve a command token to an existing regular file, or None."""
    if not token:
        return None
    try:
        p = Path(token)
        if p.is_absolute():
            return p.resolve() if p.is_file() else None
        if candidate_cwd:
            cand_path = Path(candidate_cwd) / p
            if cand_path.is_file():
                return cand_path.resolve()
        cwd_path = Path.cwd() / p
        if cwd_path.is_file():
            return cwd_path.resolve()
    except OSError:
        return None
    return None


def _capture_oracle_snapshot(
    oracle_command: str,
    candidate_cwd: str | None = None,
    base_snapshot: dict[str, tuple[str, bytes]] | None = None,
) -> tuple[list[str], dict[str, tuple[str, bytes]], list[tuple[int, str]], str]:
    """Parse ``oracle_command`` and snapshot any referenced oracle script files.

    Returns ``(argv, snapshot, token_refs, mode)`` where ``snapshot`` maps
    resolved file path strings to ``(sha256_hex, raw_bytes)`` and ``token_refs``
    lists ``(argv_index, resolved_path_str)`` entries to rewrite into an
    isolated read-only tempdir.
    """
    argv = _parse_command_argv(oracle_command)
    snapshot: dict[str, tuple[str, bytes]] = dict(base_snapshot or {})
    token_refs: list[tuple[int, str]] = []
    mode = "none"
    captured_first_positional = False

    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "-c":
            mode = "inline_command"
            break
        if tok.lower() == "-file":
            i += 1
            if i < len(argv):
                resolved = _resolve_existing_file(argv[i], candidate_cwd)
                if resolved is not None:
                    resolved_str = str(resolved)
                    if resolved_str not in snapshot:
                        raw_bytes = resolved.read_bytes()
                        snapshot[resolved_str] = (hashlib.sha256(raw_bytes).hexdigest(), raw_bytes)
                    token_refs.append((i, resolved_str))
                    captured_first_positional = True
            i += 1
            continue
        if tok == "-m":
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue

        resolved = _resolve_existing_file(tok, candidate_cwd)
        if resolved is not None:
            should_capture = (not captured_first_positional) or (
                resolved.suffix.lower() in _ORACLE_SCRIPT_EXTS
            )
            if should_capture:
                resolved_str = str(resolved)
                if resolved_str not in snapshot:
                    raw_bytes = resolved.read_bytes()
                    snapshot[resolved_str] = (hashlib.sha256(raw_bytes).hexdigest(), raw_bytes)
                token_refs.append((i, resolved_str))
                captured_first_positional = True
        i += 1

    if token_refs:
        mode = "isolated_readonly_tempdir"
    elif mode != "inline_command":
        mode = "inline_command"

    return argv, snapshot, token_refs, mode


def _sha256_file_or_missing(path: str | Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return "MISSING"


def _cleanup_isolated_dir(iso_dir: Path) -> None:
    """Clear read-only bits and remove an isolated oracle tempdir."""
    if not iso_dir.exists():
        return
    try:
        for child in iso_dir.rglob("*"):
            try:
                os.chmod(child, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
        os.chmod(iso_dir, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    except OSError:
        pass
    shutil.rmtree(iso_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Process tree helpers (Popen + exact PID cancellation)
# ---------------------------------------------------------------------------

def _popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _kill_process_tree(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _run_argv_command(
    argv: list[str],
    cwd: str,
    timeout: float,
    *,
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
    on_exit: Callable[[], None] | None = None,
) -> tuple[int | None, float, bool, str, str, int | None]:
    start = time.monotonic()
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            cwd=cwd,
            env=_build_scrubbed_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **_popen_kwargs(),
        )
        if on_start is not None:
            on_start(proc)
        stdout, stderr = proc.communicate(timeout=timeout)
        elapsed = round(time.monotonic() - start, 6)
        return (
            proc.returncode,
            elapsed,
            False,
            _tail(stdout),
            _tail(stderr),
            proc.pid,
        )
    except (FileNotFoundError, OSError) as exc:
        elapsed = round(time.monotonic() - start, 6)
        return (127, elapsed, False, "", f"command execution error: {exc}", None)
    except subprocess.TimeoutExpired:
        pid = proc.pid if proc is not None else None
        _kill_process_tree(pid)
        stdout_text = ""
        stderr_text = ""
        if proc is not None:
            try:
                out_rem, err_rem = proc.communicate(timeout=5.0)
                stdout_text = _tail(out_rem)
                stderr_text = _tail(err_rem)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
        elapsed = round(time.monotonic() - start, 6)
        return (None, elapsed, True, stdout_text, stderr_text, pid)
    finally:
        if on_exit is not None:
            on_exit()


def _run_shell_command(
    command: str,
    cwd: str,
    timeout: float,
    *,
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
    on_exit: Callable[[], None] | None = None,
) -> tuple[int | None, float, bool, str, str, int | None]:
    """Validate and execute ``command`` with ``shell=False`` and scrubbed env."""
    start = time.monotonic()
    try:
        argv = _parse_command_argv(command)
    except ValueError as exc:
        elapsed = round(time.monotonic() - start, 6)
        return (126, elapsed, False, "", f"command rejected: {exc}", None)
    return _run_argv_command(
        argv,
        cwd,
        timeout,
        on_start=on_start,
        on_exit=on_exit,
    )


def run_candidate(
    spec: CandidateSpec,
    oracle_command: str | None,
    timeout: float,
    *,
    on_proc_start: Callable[[str, subprocess.Popen[str]], None] | None = None,
    on_proc_exit: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    oracle_snapshot: dict[str, tuple[str, bytes]] | None = None,
) -> CandidateResult:
    if not _has_oracle_command(oracle_command):
        return CandidateResult(
            name=spec.name,
            cwd=spec.cwd,
            command=spec.command,
            candidate_rc=None,
            candidate_elapsed_s=0.0,
            candidate_timed_out=False,
            candidate_stdout_tail="",
            candidate_stderr_tail="",
            oracle_command=oracle_command,
            oracle_rc=None,
            oracle_elapsed_s=0.0,
            oracle_timed_out=False,
            oracle_stdout_tail="",
            oracle_stderr_tail="error: --oracle command is required (fail-closed)",
            total_elapsed_s=0.0,
            passed=False,
            cancelled=False,
            cancel_reason="",
            pid=None,
            oracle_isolated=False,
            oracle_isolation_mode="none",
            oracle_tampered=False,
            oracle_pre_sha256={},
            oracle_post_sha256={},
        )

    assert oracle_command is not None

    if cancel_event is not None and cancel_event.is_set():
        return CandidateResult(
            name=spec.name,
            cwd=spec.cwd,
            command=spec.command,
            candidate_rc=None,
            candidate_elapsed_s=0.0,
            candidate_timed_out=False,
            candidate_stdout_tail="",
            candidate_stderr_tail="",
            oracle_command=oracle_command,
            oracle_rc=None,
            oracle_elapsed_s=0.0,
            oracle_timed_out=False,
            oracle_stdout_tail="",
            oracle_stderr_tail="",
            total_elapsed_s=0.0,
            passed=False,
            cancelled=True,
            cancel_reason="skipped_after_first_pass",
            pid=None,
        )

    # Snapshot oracle script files BEFORE running the candidate.
    oracle_argv: list[str] | None = None
    snapshot: dict[str, tuple[str, bytes]] = {}
    token_refs: list[tuple[int, str]] = []
    oracle_mode = "none"
    oracle_parse_error: str | None = None
    oracle_pre_sha256: dict[str, str] = {}
    oracle_post_sha256: dict[str, str] = {}
    oracle_isolated = False
    oracle_tampered = False

    try:
        oracle_argv, snapshot, token_refs, oracle_mode = _capture_oracle_snapshot(
            oracle_command,
            candidate_cwd=spec.cwd,
            base_snapshot=oracle_snapshot,
        )
        ref_paths = sorted({src_path for _, src_path in token_refs})
        if ref_paths:
            oracle_pre_sha256 = {src_path: snapshot[src_path][0] for src_path in ref_paths}
        else:
            oracle_pre_sha256 = {
                "<inline>": hashlib.sha256(oracle_command.encode("utf-8")).hexdigest()
            }
    except (ValueError, OSError) as exc:
        oracle_parse_error = f"command rejected: {exc}"
        oracle_mode = "none"

    def _start(proc: subprocess.Popen[str]) -> None:
        if on_proc_start is not None:
            on_proc_start(spec.name, proc)

    def _exit() -> None:
        if on_proc_exit is not None:
            on_proc_exit(spec.name)

    cand_rc, cand_elapsed, cand_timed_out, cand_out, cand_err, cand_pid = _run_shell_command(
        spec.command,
        spec.cwd,
        timeout,
        on_start=_start,
        on_exit=_exit,
    )

    was_cancelled = cancel_event is not None and cancel_event.is_set() and cand_rc != 0

    oracle_rc: int | None = None
    oracle_elapsed = 0.0
    oracle_timed_out = False
    oracle_out = ""
    oracle_err = ""

    if (
        not cand_timed_out
        and cand_rc == 0
        and not (cancel_event is not None and cancel_event.is_set())
    ):
        if oracle_parse_error is not None or oracle_argv is None:
            oracle_rc = 126
            oracle_err = oracle_parse_error or "oracle command rejected"
            oracle_isolated = False
            oracle_mode = "none"
        elif token_refs:
            ref_paths = sorted({src_path for _, src_path in token_refs})
            # Post-candidate source integrity check before executing the oracle.
            tampered_src: list[str] = []
            for src_path in ref_paths:
                pre_sha, _ = snapshot[src_path]
                post_sha = _sha256_file_or_missing(src_path)
                oracle_post_sha256[src_path] = post_sha
                if post_sha != pre_sha:
                    tampered_src.append(src_path)

            if tampered_src:
                oracle_tampered = True
                oracle_isolated = False
                oracle_mode = "tampered"
                oracle_rc = None
                oracle_err = (
                    "ORACLE_TAMPER_DETECTED: source oracle modified or deleted before execution: "
                    + ", ".join(tampered_src)
                )
            else:
                iso_dir = Path(tempfile.mkdtemp(prefix="fp_oracle_iso_"))
                if _is_within(iso_dir, Path(spec.cwd)):
                    _cleanup_isolated_dir(iso_dir)
                    oracle_tampered = True
                    oracle_isolated = False
                    oracle_mode = "tampered"
                    oracle_rc = None
                    oracle_err = (
                        "ORACLE_TAMPER_DETECTED: isolated oracle tempdir resolved inside candidate cwd"
                    )
                else:
                    try:
                        iso_paths: dict[str, Path] = {}
                        for idx, src_path in enumerate(ref_paths):
                            _, raw_bytes = snapshot[src_path]
                            iso_path = iso_dir / f"{idx}_{Path(src_path).name}"
                            iso_path.write_bytes(raw_bytes)
                            os.chmod(iso_path, stat.S_IREAD)
                            iso_paths[src_path] = iso_path

                        iso_argv = list(oracle_argv)
                        for tok_idx, src_path in token_refs:
                            iso_argv[tok_idx] = str(iso_paths[src_path])

                        oracle_rc, oracle_elapsed, oracle_timed_out, oracle_out, oracle_err, _ = (
                            _run_argv_command(
                                iso_argv,
                                spec.cwd,
                                timeout,
                                on_start=_start,
                                on_exit=_exit,
                            )
                        )

                        # Post-oracle integrity check on BOTH source and isolated copies.
                        tampered_after: list[str] = []
                        for src_path in ref_paths:
                            pre_sha, _ = snapshot[src_path]
                            post_src_sha = _sha256_file_or_missing(src_path)
                            oracle_post_sha256[src_path] = post_src_sha
                            if post_src_sha != pre_sha:
                                tampered_after.append(src_path)
                            post_iso_sha = _sha256_file_or_missing(iso_paths[src_path])
                            if post_iso_sha != pre_sha:
                                tampered_after.append(str(iso_paths[src_path]))

                        if tampered_after:
                            oracle_tampered = True
                            oracle_isolated = False
                            oracle_mode = "tampered"
                            msg = (
                                "ORACLE_TAMPER_DETECTED: oracle modified during execution: "
                                + ", ".join(tampered_after)
                            )
                            oracle_err = f"{oracle_err}\n{msg}".strip() if oracle_err else msg
                        else:
                            oracle_isolated = True
                            oracle_mode = "isolated_readonly_tempdir"
                    finally:
                        _cleanup_isolated_dir(iso_dir)
        else:
            oracle_rc, oracle_elapsed, oracle_timed_out, oracle_out, oracle_err, _ = (
                _run_shell_command(
                    oracle_command,
                    spec.cwd,
                    timeout,
                    on_start=_start,
                    on_exit=_exit,
                )
            )
            oracle_isolated = False
            oracle_mode = "inline_command"
            oracle_post_sha256 = dict(oracle_pre_sha256)

        if cancel_event is not None and cancel_event.is_set() and oracle_rc != 0:
            was_cancelled = True

    if cancel_event is not None and cancel_event.is_set() and oracle_rc is None and cand_rc == 0 and not oracle_tampered:
        was_cancelled = True

    oracle_passed = (
        _has_oracle_command(oracle_command)
        and (not oracle_timed_out)
        and (oracle_rc == 0)
        and (not oracle_tampered)
    )
    passed = (not was_cancelled) and (not cand_timed_out) and (cand_rc == 0) and oracle_passed
    total_elapsed = round(cand_elapsed + oracle_elapsed, 6)

    return CandidateResult(
        name=spec.name,
        cwd=spec.cwd,
        command=spec.command,
        candidate_rc=cand_rc,
        candidate_elapsed_s=cand_elapsed,
        candidate_timed_out=cand_timed_out,
        candidate_stdout_tail=cand_out,
        candidate_stderr_tail=cand_err,
        oracle_command=oracle_command,
        oracle_rc=oracle_rc,
        oracle_elapsed_s=oracle_elapsed,
        oracle_timed_out=oracle_timed_out,
        oracle_stdout_tail=oracle_out,
        oracle_stderr_tail=oracle_err,
        total_elapsed_s=total_elapsed,
        passed=passed,
        cancelled=was_cancelled,
        cancel_reason="cancelled_after_first_pass" if was_cancelled else "",
        pid=cand_pid,
        oracle_isolated=oracle_isolated,
        oracle_isolation_mode=oracle_mode,
        oracle_tampered=oracle_tampered,
        oracle_pre_sha256=oracle_pre_sha256,
        oracle_post_sha256=oracle_post_sha256,
    )


# ---------------------------------------------------------------------------
# Worktree cleanup & S* distinguishing-input tie-breaker
# ---------------------------------------------------------------------------

def _remove_worktree(repo_root: Path | None, worktree_path: str) -> bool:
    wt = Path(worktree_path)
    if not wt.exists():
        return True
    git_dir = repo_root if (repo_root is not None and repo_root.exists()) else wt.parent
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(wt)],
        cwd=str(git_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    return not wt.exists()


def _candidate_fingerprint(res: CandidateResult) -> str:
    """Compute a digest representing candidate output/diff for divergence check."""
    diff_text = ""
    cwd_path = Path(res.cwd)
    if (cwd_path / ".git").exists():
        proc = subprocess.run(
            ["git", "diff"],
            cwd=str(cwd_path),
            capture_output=True,
            text=True,
            check=False,
        )
        diff_text = proc.stdout or ""
    blob = json.dumps(
        {
            "stdout": res.candidate_stdout_tail,
            "oracle_stdout": res.oracle_stdout_tail,
            "diff": diff_text,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _run_tie_breaker(
    passing: list[CandidateResult],
    distinguishing_inputs: Sequence[str],
    timeout: float,
) -> tuple[list[CandidateResult], dict[str, Any]]:
    fingerprints = {res.name: _candidate_fingerprint(res) for res in passing}
    divergent = len(set(fingerprints.values())) > 1
    initial_names = [res.name for res in passing]

    contenders = list(passing)
    checks: list[dict[str, Any]] = []
    decisive_command: str | None = None

    if divergent:
        for cmd in distinguishing_inputs:
            cmd_results: dict[str, dict[str, Any]] = {}
            passed_subset: list[CandidateResult] = []
            for res in contenders:
                rc, elapsed, timed_out, _out, _err, _pid = _run_shell_command(
                    cmd, res.cwd, timeout
                )
                ok = (not timed_out) and (rc == 0)
                cmd_results[res.name] = {
                    "rc": rc,
                    "passed": ok,
                    "elapsed_s": elapsed,
                    "timed_out": timed_out,
                }
                if ok:
                    passed_subset.append(res)

            separated = 0 < len(passed_subset) < len(contenders)
            checks.append(
                {
                    "command": cmd,
                    "results": cmd_results,
                    "separated": separated,
                }
            )
            if separated:
                contenders = passed_subset
                if decisive_command is None:
                    decisive_command = cmd
                if len(contenders) == 1:
                    break

    contenders.sort(key=lambda r: (r.total_elapsed_s, r.name))
    selected = contenders[0].name if contenders else None
    receipt = {
        "triggered": True,
        "divergent": divergent,
        "initial_passing": initial_names,
        "final_contenders": [r.name for r in contenders],
        "decisive_command": decisive_command,
        "checks": checks,
        "selected_winner": selected,
    }
    return contenders, receipt


def _compute_promotion_gates(
    winner: str | None,
    requested_gates: dict[str, Any] | None = None,
    *,
    oracle_command: str | None = None,
) -> dict[str, bool]:
    g = requested_gates or {}
    oracle_ok = (winner is not None) and _has_oracle_command(oracle_command) and bool(g.get("oracle", True))
    ci_ok = bool(g.get("ci", False))
    holdout_ok = bool(g.get("holdout", False))
    colmad_ok = bool(g.get("colmad", False))
    return {
        "oracle": oracle_ok,
        "ci": ci_ok,
        "holdout": holdout_ok,
        "colmad": colmad_ok,
    }


def run_race(
    candidates: Sequence[CandidateSpec],
    oracle_command: str | None,
    timeout: float = 300.0,
    max_workers: int | None = None,
    *,
    race_id: str | None = None,
    cancel_on_first_pass: bool = False,
    distinguishing_inputs: Sequence[str] | None = None,
    promotion_gates: dict[str, Any] | None = None,
    evidence_mode_override: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, object]:
    if len(candidates) < 2:
        raise ValueError("At least 2 candidates are required for a speculative race.")

    spec_by_name: dict[str, CandidateSpec] = {}
    for spec in candidates:
        if spec.name in spec_by_name:
            raise ValueError(f"Duplicate candidate name: {spec.name!r}")
        spec_by_name[spec.name] = spec

    workers = len(candidates) if max_workers is None else max_workers
    if workers < 1:
        raise ValueError("--max-workers must be >= 1.")

    resolved_race_id = race_id or f"race-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"

    if not _has_oracle_command(oracle_command):
        return {
            "schema_version": "RaceVerdictV1",
            "race_id": resolved_race_id,
            "evidence_mode": "failed",
            "winner": None,
            "all_failed": True,
            "auto_promoted": False,
            "promotion_gates": {
                "oracle": False,
                "ci": False,
                "holdout": False,
                "colmad": False,
            },
            "promoted_branch": None,
            "oracle_command": None,
            "oracle_isolated": False,
            "oracle_isolation_mode": "none",
            "oracle_tampered": False,
            "oracle_pre_sha256": {},
            "oracle_post_sha256": {},
            "cancelled_losers": [],
            "cleaned_worktrees": [],
            "tie_breaker": None,
            "verdicts": [],
            "candidates": [],
            "error": (
                "error: --oracle command is required "
                "(fail-closed: cannot declare a winner without an objective oracle)"
            ),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    assert oracle_command is not None

    # Capture shared oracle files ONCE before any candidate executes.
    shared_oracle_snapshot: dict[str, tuple[str, bytes]] = {}
    shared_oracle_mode = "none"
    try:
        _, shared_oracle_snapshot, shared_refs, shared_oracle_mode = _capture_oracle_snapshot(
            oracle_command, candidate_cwd=None
        )
        if not shared_refs:
            shared_oracle_snapshot = {}
    except (ValueError, OSError):
        shared_oracle_snapshot = {}
        shared_oracle_mode = "none"

    lock = threading.Lock()
    active_procs: dict[str, subprocess.Popen[str]] = {}
    cancel_event = threading.Event()
    cancelled_losers: list[dict[str, Any]] = []
    first_winner_name: str | None = None

    def _on_proc_start(name: str, proc: subprocess.Popen[str]) -> None:
        with lock:
            if cancel_event.is_set():
                pid = proc.pid
                _kill_process_tree(pid)
                cancelled_losers.append(
                    {
                        "name": name,
                        "pid": pid,
                        "reason": f"cancelled_after_first_pass:{first_winner_name}",
                    }
                )
                return
            active_procs[name] = proc

    def _on_proc_exit(name: str) -> None:
        with lock:
            active_procs.pop(name, None)

    results_by_name: dict[str, CandidateResult] = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(
                run_candidate,
                spec,
                oracle_command,
                timeout,
                on_proc_start=_on_proc_start,
                on_proc_exit=_on_proc_exit,
                cancel_event=cancel_event if cancel_on_first_pass else None,
                oracle_snapshot=shared_oracle_snapshot,
            ): spec.name
            for spec in candidates
        }
        for future in as_completed(future_map):
            res = future.result()
            results_by_name[res.name] = res
            if cancel_on_first_pass and res.passed:
                to_kill: list[tuple[str, int]] = []
                with lock:
                    if not cancel_event.is_set():
                        cancel_event.set()
                        first_winner_name = res.name
                        for other_name, proc in list(active_procs.items()):
                            if other_name != res.name and proc.pid:
                                to_kill.append((other_name, proc.pid))
                                active_procs.pop(other_name, None)
                for other_name, pid in to_kill:
                    _kill_process_tree(pid)
                    cancelled_losers.append(
                        {
                            "name": other_name,
                            "pid": pid,
                            "reason": f"cancelled_after_first_pass:{res.name}",
                        }
                    )

    results = [results_by_name[spec.name] for spec in candidates]

    # Merge pre/post SHA-256 digests and perform final post-race check on shared oracle files.
    merged_pre_sha256: dict[str, str] = {}
    merged_post_sha256: dict[str, str] = {}
    for src_path, (pre_sha, _) in shared_oracle_snapshot.items():
        merged_pre_sha256[src_path] = pre_sha
    for res in results:
        merged_pre_sha256.update(res.oracle_pre_sha256)
        merged_post_sha256.update(res.oracle_post_sha256)

    tampered_shared: list[str] = []
    for src_path, (pre_sha, _) in shared_oracle_snapshot.items():
        post_sha = _sha256_file_or_missing(src_path)
        merged_post_sha256[src_path] = post_sha
        if post_sha != pre_sha:
            tampered_shared.append(src_path)

    any_tampered = bool(tampered_shared) or any(res.oracle_tampered for res in results)
    race_error: str | None = None
    if tampered_shared:
        race_error = (
            "ORACLE_TAMPER_DETECTED: shared oracle modified or deleted during race: "
            + ", ".join(tampered_shared)
        )

    passing = [] if any_tampered else [res for res in results if res.passed]
    passing.sort(key=lambda res: (res.total_elapsed_s, res.name))

    tie_breaker: dict[str, Any] | None = None
    if len(passing) >= 2 and distinguishing_inputs:
        passing, tie_breaker = _run_tie_breaker(passing, distinguishing_inputs, timeout)

    winner = None if any_tampered else (passing[0].name if passing else None)

    cleaned_worktrees: list[str] = []
    if cancel_on_first_pass and winner is not None:
        loser_names = {entry["name"] for entry in cancelled_losers}
        for spec in candidates:
            if spec.name != winner and spec.name in loser_names and spec.managed_worktree and spec.worktree_path:
                if _remove_worktree(repo_root, spec.worktree_path):
                    cleaned_worktrees.append(spec.worktree_path)

    gates = _compute_promotion_gates(winner, promotion_gates, oracle_command=oracle_command)
    if any_tampered:
        gates["oracle"] = False
    auto_promoted = (winner is not None) and all(gates.values())
    promoted_branch = spec_by_name[winner].branch if (auto_promoted and winner is not None) else None

    executed_oracles = [res for res in results if res.oracle_rc is not None or res.oracle_timed_out]
    if any_tampered:
        oracle_isolated_summary = False
        oracle_isolation_mode_summary = "tampered"
    elif executed_oracles:
        oracle_isolated_summary = all(res.oracle_isolated for res in executed_oracles)
        modes = {res.oracle_isolation_mode for res in executed_oracles}
        oracle_isolation_mode_summary = next(iter(modes)) if len(modes) == 1 else "mixed"
    else:
        oracle_isolated_summary = False
        oracle_isolation_mode_summary = shared_oracle_mode if shared_oracle_snapshot else "none"

    if evidence_mode_override is not None:
        if evidence_mode_override not in VALID_EVIDENCE_MODES:
            raise ValueError(
                f"Invalid evidence_mode {evidence_mode_override!r}; expected one of {sorted(VALID_EVIDENCE_MODES)}."
            )
        evidence_mode = evidence_mode_override
    else:
        if any_tampered:
            evidence_mode = "failed"
        elif winner is not None:
            evidence_mode = "live"
        elif any(res.candidate_timed_out or res.oracle_timed_out for res in results):
            evidence_mode = "incomplete"
        else:
            evidence_mode = "failed"

    verdicts = [
        {
            "name": res.name,
            "passed": res.passed,
            "cancelled": res.cancelled,
            "timed_out": res.candidate_timed_out or res.oracle_timed_out,
            "total_elapsed_s": res.total_elapsed_s,
            "candidate_rc": res.candidate_rc,
            "oracle_rc": res.oracle_rc,
            "branch": spec_by_name[res.name].branch,
            "oracle_isolated": res.oracle_isolated,
            "oracle_isolation_mode": res.oracle_isolation_mode,
            "oracle_tampered": res.oracle_tampered,
        }
        for res in results
    ]

    receipt: dict[str, object] = {
        "schema_version": "RaceVerdictV1",
        "race_id": resolved_race_id,
        "evidence_mode": evidence_mode,
        "winner": winner,
        "all_failed": winner is None,
        "auto_promoted": auto_promoted,
        "promotion_gates": gates,
        "promoted_branch": promoted_branch,
        "oracle_command": oracle_command,
        "oracle_isolated": oracle_isolated_summary,
        "oracle_isolation_mode": oracle_isolation_mode_summary,
        "oracle_tampered": any_tampered,
        "oracle_pre_sha256": merged_pre_sha256,
        "oracle_post_sha256": merged_post_sha256,
        "cancelled_losers": cancelled_losers,
        "cleaned_worktrees": cleaned_worktrees,
        "tie_breaker": tie_breaker,
        "verdicts": verdicts,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "candidates": [asdict(res) for res in results],
    }
    if race_error is not None:
        receipt["error"] = race_error
    return receipt


def run_manifest_race(
    manifest: dict[str, Any],
    *,
    timeout_override: float | None = None,
    max_workers_override: int | None = None,
    cancel_on_first_pass_override: bool | None = None,
) -> dict[str, object]:
    """Load and execute a ``SpeculativeRaceManifestV1`` mapping."""
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be a JSON object.")
    schema_version = manifest.get("schema_version")
    if schema_version != "SpeculativeRaceManifestV1":
        raise ValueError(
            f"Unsupported manifest schema_version {schema_version!r}; expected 'SpeculativeRaceManifestV1'."
        )

    raw_candidates = manifest.get("candidates")
    if not isinstance(raw_candidates, list) or len(raw_candidates) < 2:
        raise ValueError("Manifest 'candidates' must be a list with at least 2 entries.")

    repo_root_str = manifest.get("repo_root")
    repo_root = Path(repo_root_str).resolve() if repo_root_str else None
    base_ref = str(manifest.get("base_ref", "HEAD"))

    specs: list[CandidateSpec] = []
    for entry in raw_candidates:
        if not isinstance(entry, dict):
            raise ValueError("Each manifest candidate entry must be a JSON object.")
        name = str(entry.get("name", "")).strip()
        command = str(entry.get("command", "")).strip()
        if not name or not command:
            raise ValueError("Each manifest candidate requires non-empty 'name' and 'command'.")
        managed_wt = bool(entry.get("managed_worktree", False))
        wt_path_str = entry.get("worktree_path")
        branch = entry.get("branch")
        cwd_str = entry.get("cwd") or wt_path_str or str(Path.cwd())

        if managed_wt and wt_path_str and repo_root is not None:
            wt_path = Path(wt_path_str).resolve()
            if not wt_path.exists():
                wt_branch = str(branch or f"race/{manifest.get('race_id', 'manifest')}/{name}")
                create_isolated_worktree(repo_root, base_ref, wt_path, wt_branch)
                branch = wt_branch
            cwd_str = str(wt_path)
            wt_path_str = str(wt_path)

        cwd_resolved = str(Path(cwd_str).resolve())
        if not Path(cwd_resolved).is_dir():
            raise ValueError(
                f"Manifest candidate {name!r} cwd does not exist or is not a directory: {cwd_resolved!r}."
            )
        specs.append(
            CandidateSpec(
                name=name,
                cwd=cwd_resolved,
                command=command,
                worktree_path=str(Path(wt_path_str).resolve()) if wt_path_str else None,
                branch=str(branch) if branch else None,
                managed_worktree=managed_wt,
            )
        )

    timeout = float(timeout_override if timeout_override is not None else manifest.get("timeout", 300.0))
    if timeout <= 0:
        raise ValueError("--timeout must be > 0.")

    max_workers = max_workers_override if max_workers_override is not None else manifest.get("max_workers")
    cancel_on_first_pass = (
        cancel_on_first_pass_override
        if cancel_on_first_pass_override is not None
        else bool(manifest.get("cancel_on_first_pass", False))
    )
    oracle_command = manifest.get("oracle_command")
    distinguishing_inputs = manifest.get("distinguishing_inputs") or None
    promotion_gates = manifest.get("promotion_gates") or None
    race_id = str(manifest.get("race_id") or f"race-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")

    receipt = run_race(
        candidates=specs,
        oracle_command=oracle_command,
        timeout=timeout,
        max_workers=max_workers,
        race_id=race_id,
        cancel_on_first_pass=cancel_on_first_pass,
        distinguishing_inputs=distinguishing_inputs,
        promotion_gates=promotion_gates,
        evidence_mode_override=manifest.get("evidence_mode"),
        repo_root=repo_root,
    )

    json_out = manifest.get("json_out")
    if json_out:
        storage_io.atomic_write_json(Path(json_out), receipt, indent=2, sort_keys=True)
    return receipt


# ---------------------------------------------------------------------------
# Merged live topology race harness (from scripts/live_topology_race.py)
# ---------------------------------------------------------------------------

@dataclass
class CostBreakdown:
    """Recorded execution cost components for a single contestant."""

    worker_calls: float = 0.0
    retries: float = 0.0
    coordination: float = 0.0
    idle_waits: float = 0.0
    cleanup: float = 0.0

    @property
    def total(self) -> float:
        return (
            float(self.worker_calls)
            + float(self.retries)
            + float(self.coordination)
            + float(self.idle_waits)
            + float(self.cleanup)
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CostBreakdown":
        if not data:
            return cls()
        return cls(
            worker_calls=float(data.get("worker_calls", 0.0)),
            retries=float(data.get("retries", 0.0)),
            coordination=float(data.get("coordination", 0.0)),
            idle_waits=float(data.get("idle_waits", 0.0)),
            cleanup=float(data.get("cleanup", 0.0)),
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "worker_calls": float(self.worker_calls),
            "retries": float(self.retries),
            "coordination": float(self.coordination),
            "idle_waits": float(self.idle_waits),
            "cleanup": float(self.cleanup),
            "total": round(self.total, 6),
        }


@dataclass
class AcceptanceResult:
    """Blind independent read-only acceptance evaluation result."""

    patch_id: str
    command: list[str]
    exit_code: int
    passed_checks: int
    total_checks: int
    tests: dict[str, str] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    diff_stat: str = ""
    changed_files: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    timed_out: bool = False

    @property
    def passed(self) -> bool:
        return (
            not self.timed_out
            and self.exit_code == 0
            and self.total_checks > 0
            and self.passed_checks == self.total_checks
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "passed": self.passed,
            "passed_checks": self.passed_checks,
            "total_checks": self.total_checks,
            "tests": dict(self.tests),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "diff_stat": self.diff_stat,
            "changed_files": list(self.changed_files),
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "timed_out": self.timed_out,
        }


@dataclass
class ContestantResult:
    """Full recorded outcome for one contestant in a live topology race."""

    contestant: str
    patch_id: str
    run_order_index: int
    worktree_path: str
    state_dir: str
    status: str  # "completed" | "failed" | "timeout" | "no_patch"
    evidence_mode: str  # "live" | "failed" | "incomplete" (never "simulated")
    patch_produced: bool
    elapsed_seconds: float
    cost: CostBreakdown
    acceptance: AcceptanceResult | None = None
    error: str = ""
    rank: int = 0

    def sort_key(self) -> tuple[int, int, float, float, str]:
        passed_checks = self.acceptance.passed_checks if self.acceptance else 0
        live_flag = 1 if (self.evidence_mode == "live" and self.patch_produced) else 0
        return (
            -passed_checks,
            -live_flag,
            float(self.elapsed_seconds),
            float(self.cost.total),
            self.contestant,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "contestant": self.contestant,
            "patch_id": self.patch_id,
            "run_order_index": self.run_order_index,
            "worktree_path": self.worktree_path,
            "state_dir": self.state_dir,
            "status": self.status,
            "evidence_mode": self.evidence_mode,
            "patch_produced": self.patch_produced,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "cost": self.cost.to_dict(),
            "acceptance": self.acceptance.to_dict() if self.acceptance else None,
            "error": self.error,
        }


def rotated_order(contestants: tuple[str, ...] = CONTESTANTS, rotation: int = 0) -> list[str]:
    """Return contestants in a deterministically rotated execution order."""
    n = len(contestants)
    if n == 0:
        return []
    shift = rotation % n
    return list(contestants[shift:]) + list(contestants[:shift])


def make_anonymized_patch_id(race_id: str, contestant: str, base_ref: str) -> str:
    """Create a deterministic anonymized patch ID for blind evaluation."""
    digest = hashlib.sha256(f"{race_id}:{base_ref}:{contestant}".encode("utf-8")).hexdigest()[:12]
    return f"patch-{digest}"


def _run_git(repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-c", "core.longpaths=true", *args] if os.name == "nt" else ["git", *args]
    return subprocess.run(
        cmd,
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=check,
    )


def create_isolated_worktree(
    repo_root: Path,
    base_ref: str,
    worktree_path: Path,
    branch_name: str,
) -> Path:
    """Create (or reuse) an isolated git worktree at ``base_ref``."""
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if worktree_path.exists():
        return worktree_path
    _run_git(
        repo_root,
        ["worktree", "add", "-B", branch_name, str(worktree_path), base_ref],
        check=True,
    )
    return worktree_path


def get_diff_summary(worktree_path: Path, base_ref: str) -> tuple[str, list[str], bool]:
    """Return ``(diff_stat, changed_files, patch_produced)`` against ``base_ref``."""
    stat_proc = _run_git(worktree_path, ["diff", "--stat", base_ref], check=False)
    names_proc = _run_git(worktree_path, ["diff", "--name-only", base_ref], check=False)
    status_proc = _run_git(worktree_path, ["status", "--porcelain"], check=False)

    changed_files = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    untracked = [
        line[3:].strip()
        for line in status_proc.stdout.splitlines()
        if line.startswith("?? ") and line[3:].strip()
    ]
    all_files = sorted(set(changed_files + untracked))
    patch_produced = bool(all_files)
    diff_stat = stat_proc.stdout.strip()
    if not diff_stat and untracked:
        diff_stat = f"{len(untracked)} untracked file(s): {', '.join(untracked)}"
    return diff_stat, all_files, patch_produced


def parse_pytest_results(stdout: str, stderr: str) -> dict[str, str]:
    """Parse per-test pass/fail outcomes from pytest ``-v`` output."""
    combined = f"{stdout}\n{stderr}"
    tests: dict[str, str] = {}
    for match in _PYTEST_LINE_RE.finditer(combined):
        tests[match.group("node")] = match.group("status")
    return tests


def run_blind_acceptance(
    worktree_path: Path,
    base_ref: str,
    patch_id: str,
    acceptance_cmd: list[str],
    *,
    timeout_seconds: float = 120.0,
    extra_env: dict[str, str] | None = None,
) -> AcceptanceResult:
    """Run the pinned independent acceptance command with ``PYTHONPATH=""``."""
    diff_stat, changed_files, _ = get_diff_summary(worktree_path, base_ref)

    env = _build_scrubbed_env(extra_env={"PYTHONPATH": "", **(extra_env or {})})

    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            acceptance_cmd,
            cwd=str(worktree_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        exit_code = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + "\n[ACCEPTANCE TIMEOUT]"
    elapsed = time.monotonic() - t0

    tests = parse_pytest_results(stdout, stderr)
    if tests:
        passed_checks = sum(1 for status in tests.values() if status in {"PASSED", "XFAIL"})
        total_checks = len(tests)
    else:
        passed_checks = 1 if (not timed_out and exit_code == 0) else 0
        total_checks = 1

    return AcceptanceResult(
        patch_id=patch_id,
        command=list(acceptance_cmd),
        exit_code=exit_code,
        passed_checks=passed_checks,
        total_checks=total_checks,
        tests=tests,
        stdout=stdout,
        stderr=stderr,
        diff_stat=diff_stat,
        changed_files=changed_files,
        elapsed_seconds=elapsed,
        timed_out=timed_out,
    )


def _execute_contestant_command(
    contestant: str,
    worktree_path: Path,
    contestant_state_dir: Path,
    command: list[str] | None,
    timeout_seconds: float,
) -> tuple[str, float, str, CostBreakdown]:
    """Run a contestant's real builder command in its isolated worktree."""
    if not command:
        return "no_patch", 0.0, f"no runner command configured for {contestant}", CostBreakdown()

    contestant_state_dir.mkdir(parents=True, exist_ok=True)
    cost_file = contestant_state_dir / "cost.json"
    env = _build_scrubbed_env(
        extra_env={
            "RACE_CONTESTANT": contestant,
            "RACE_WORKTREE": str(worktree_path),
            "RACE_STATE_DIR": str(contestant_state_dir),
            "RACE_COST_FILE": str(cost_file),
        }
    )

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=str(worktree_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        elapsed = time.monotonic() - t0
        cost = CostBreakdown()
        if cost_file.exists():
            try:
                cost = CostBreakdown.from_dict(json.loads(cost_file.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                cost = CostBreakdown(worker_calls=1.0)
        else:
            cost = CostBreakdown(worker_calls=1.0)

        if proc.returncode != 0:
            return "failed", elapsed, proc.stderr.strip() or f"exit_code={proc.returncode}", cost
        return "completed", elapsed, "", cost
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - t0
        return "timeout", elapsed, f"timed out after {timeout_seconds}s", CostBreakdown(worker_calls=1.0)


def _load_spec(spec_path: Path) -> dict[str, Any]:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Race spec must be a JSON object")
    if "acceptance_cmd" not in data or not isinstance(data["acceptance_cmd"], list):
        raise ValueError("Race spec must include 'acceptance_cmd' as a list of strings")
    return data


def _build_report(
    *,
    race_id: str,
    mode: str,
    repo_root: Path,
    base_ref: str,
    order: list[str],
    results: list[ContestantResult],
    rehearsal: bool,
) -> dict[str, Any]:
    ranked = sorted(results, key=lambda r: r.sort_key())
    for idx, item in enumerate(ranked, start=1):
        item.rank = idx

    heterarchy_rank = next((r.rank for r in ranked if r.contestant == "heterarchy"), None)
    heterarchy_finished_third = heterarchy_rank == 3

    has_live = any(r.evidence_mode == "live" for r in ranked)
    all_live = all(r.evidence_mode == "live" for r in ranked)
    overall_mode = "live" if all_live else ("incomplete" if has_live else "failed")

    winner = ranked[0].contestant if ranked and ranked[0].acceptance and ranked[0].acceptance.passed else None

    frontier_feedback = {
        "schema": "fractalpus.live_topology_race.v1",
        "race_id": race_id,
        "mode": mode,
        "rehearsal": rehearsal,
        "scored_holdout": not rehearsal,
        "evidence_mode": overall_mode,
        "winner": winner,
        "heterarchy_finished_third": heterarchy_finished_third,
        "scores": {
            r.contestant: {
                "rank": r.rank,
                "passed": bool(r.acceptance and r.acceptance.passed),
                "passed_checks": r.acceptance.passed_checks if r.acceptance else 0,
                "total_checks": r.acceptance.total_checks if r.acceptance else 0,
                "elapsed_seconds": round(r.elapsed_seconds, 6),
                "total_cost": round(r.cost.total, 6),
                "evidence_mode": r.evidence_mode,
                "status": r.status,
            }
            for r in ranked
        },
    }

    return {
        "schema": "fractalpus.live_topology_race.v1",
        "race_id": race_id,
        "mode": mode,
        "rehearsal": rehearsal,
        "repo_root": str(repo_root),
        "base_ref": base_ref,
        "run_order": order,
        "evidence_mode": overall_mode,
        "heterarchy_finished_third": heterarchy_finished_third,
        "winner": winner,
        "results": [r.to_dict() for r in ranked],
        "frontier_feedback": frontier_feedback,
    }


def format_text_summary(report: dict[str, Any]) -> str:
    """Render a concise human-readable scoreboard."""
    lines: list[str] = []
    if report.get("heterarchy_finished_third"):
        lines.append("heterarchy_finished_third: true")
    else:
        lines.append("heterarchy_finished_third: false")

    lines.append(
        f"race_id={report['race_id']} mode={report['mode']} "
        f"rehearsal={report['rehearsal']} evidence_mode={report['evidence_mode']} "
        f"winner={report.get('winner') or 'NONE'}"
    )
    lines.append("rank | contestant | status | evidence_mode | checks | elapsed_s | total_cost | patch_id")
    for r in report["results"]:
        acc = r.get("acceptance")
        checks = f"{acc['passed_checks']}/{acc['total_checks']}" if acc else "0/0"
        lines.append(
            f"{r['rank']} | {r['contestant']} | {r['status']} | {r['evidence_mode']} | "
            f"{checks} | {r['elapsed_seconds']:.3f} | {r['cost']['total']:.3f} | {r['patch_id']}"
        )
    return "\n".join(lines)


def run_live_race(
    *,
    repo_root: Path,
    base_ref: str,
    spec: dict[str, Any],
    state_dir: Path,
    resume: bool = False,
    blind_eval: bool = False,
    runner_override: Callable[[str, Path, Path], tuple[str, float, str, CostBreakdown]] | None = None,
) -> dict[str, Any]:
    """Execute or resume a real 3-way isolated live engineering race."""
    race_id = str(spec.get("race_id") or f"race-{base_ref[:8]}")
    mode = str(spec.get("mode") or "live_issue")
    rehearsal = bool(spec.get("rehearsal", mode == "rehearsal"))
    rotation = int(spec.get("rotation", 0))
    timeout_seconds = float(spec.get("timeout_seconds", 120.0))
    acceptance_timeout = float(spec.get("acceptance_timeout_seconds", 120.0))
    acceptance_cmd = [str(x) for x in spec["acceptance_cmd"]]
    contestant_commands: dict[str, list[str]] = spec.get("contestant_commands", {})

    state_dir.mkdir(parents=True, exist_ok=True)
    results_dir = state_dir / "contestants"
    worktrees_dir = state_dir / "worktrees"
    blind_manifest_path = state_dir / "blind_manifest.json"
    report_path = state_dir / "race_report.json"

    order = rotated_order(CONTESTANTS, rotation=rotation)
    blind_map: dict[str, str] = {}
    results: list[ContestantResult] = []

    for idx, contestant in enumerate(order):
        patch_id = make_anonymized_patch_id(race_id, contestant, base_ref)
        blind_map[patch_id] = contestant

        c_state_dir = results_dir / contestant
        c_state_dir.mkdir(parents=True, exist_ok=True)
        c_result_file = c_state_dir / "result.json"

        wt_path = worktrees_dir / contestant
        branch_name = f"race/{race_id}/{contestant}"

        if resume and c_result_file.exists() and not blind_eval:
            saved = json.loads(c_result_file.read_text(encoding="utf-8"))
            acc_data = saved.get("acceptance")
            acc = (
                AcceptanceResult(
                    patch_id=acc_data["patch_id"],
                    command=acc_data["command"],
                    exit_code=acc_data["exit_code"],
                    passed_checks=acc_data["passed_checks"],
                    total_checks=acc_data["total_checks"],
                    tests=acc_data.get("tests", {}),
                    stdout=acc_data.get("stdout", ""),
                    stderr=acc_data.get("stderr", ""),
                    diff_stat=acc_data.get("diff_stat", ""),
                    changed_files=acc_data.get("changed_files", []),
                    elapsed_seconds=acc_data.get("elapsed_seconds", 0.0),
                    timed_out=acc_data.get("timed_out", False),
                )
                if acc_data
                else None
            )
            results.append(
                ContestantResult(
                    contestant=saved["contestant"],
                    patch_id=saved["patch_id"],
                    run_order_index=saved["run_order_index"],
                    worktree_path=saved["worktree_path"],
                    state_dir=saved["state_dir"],
                    status=saved["status"],
                    evidence_mode=saved["evidence_mode"],
                    patch_produced=saved["patch_produced"],
                    elapsed_seconds=saved["elapsed_seconds"],
                    cost=CostBreakdown.from_dict(saved.get("cost")),
                    acceptance=acc,
                    error=saved.get("error", ""),
                )
            )
            continue

        create_isolated_worktree(repo_root, base_ref, wt_path, branch_name)

        if blind_eval:
            status = "completed"
            elapsed = 0.0
            error = ""
            cost = CostBreakdown()
            if c_result_file.exists():
                prev = json.loads(c_result_file.read_text(encoding="utf-8"))
                status = prev.get("status", status)
                elapsed = float(prev.get("elapsed_seconds", 0.0))
                error = prev.get("error", "")
                cost = CostBreakdown.from_dict(prev.get("cost"))
        elif runner_override is not None:
            status, elapsed, error, cost = runner_override(contestant, wt_path, c_state_dir)
        else:
            cmd = contestant_commands.get(contestant)
            status, elapsed, error, cost = _execute_contestant_command(
                contestant, wt_path, c_state_dir, cmd, timeout_seconds
            )

        _, _, patch_produced = get_diff_summary(wt_path, base_ref)

        acceptance: AcceptanceResult | None = None
        if patch_produced and status not in {"timeout"}:
            acceptance = run_blind_acceptance(
                wt_path,
                base_ref,
                patch_id,
                acceptance_cmd,
                timeout_seconds=acceptance_timeout,
            )
            evidence_mode = "live" if not acceptance.timed_out else "incomplete"
            if status == "completed" and not acceptance.passed:
                status = "failed"
        else:
            evidence_mode = "failed" if status in {"timeout", "failed", "no_patch"} else "incomplete"
            if not patch_produced and status == "completed":
                status = "no_patch"
                error = error or "contestant exited 0 without producing a patch"

        res = ContestantResult(
            contestant=contestant,
            patch_id=patch_id,
            run_order_index=idx,
            worktree_path=str(wt_path),
            state_dir=str(c_state_dir),
            status=status,
            evidence_mode=evidence_mode,
            patch_produced=patch_produced,
            elapsed_seconds=elapsed,
            cost=cost,
            acceptance=acceptance,
            error=error,
        )
        storage_io.atomic_write_json(c_result_file, res.to_dict(), indent=2, sort_keys=False)
        results.append(res)

    storage_io.atomic_write_json(blind_manifest_path, blind_map, indent=2, sort_keys=False)

    report = _build_report(
        race_id=race_id,
        mode=mode,
        repo_root=repo_root,
        base_ref=base_ref,
        order=order,
        results=results,
        rehearsal=rehearsal,
    )
    storage_io.atomic_write_json(report_path, report, indent=2, sort_keys=False)
    return report


def build_live_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Real (non-simulated) 3-way live engineering race harness."
    )
    parser.add_argument("--repo-root", required=True, help="Path to source git repository.")
    parser.add_argument("--base-ref", required=True, help="Pinned base commit SHA or ref.")
    parser.add_argument("--spec", required=True, help="Path to JSON race spec.")
    parser.add_argument("--state-dir", required=True, help="Directory for worktrees and state.")
    parser.add_argument("--resume", action="store_true", help="Resume completed contestants.")
    parser.add_argument(
        "--blind-eval",
        action="store_true",
        help="Re-run blind independent acceptance checks on existing worktrees.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="text",
        help="Output format (default: text).",
    )
    return parser


def live_main(argv: list[str] | None = None) -> int:
    parser = build_live_parser()
    args = parser.parse_args(argv)

    try:
        repo_root = Path(args.repo_root).resolve()
        spec = _load_spec(Path(args.spec).resolve())
        state_dir = Path(args.state_dir).resolve()

        report = run_live_race(
            repo_root=repo_root,
            base_ref=args.base_ref,
            spec=spec,
            state_dir=state_dir,
            resume=args.resume,
            blind_eval=args.blind_eval,
        )
    except (ValueError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        err_msg = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr_detail = exc.stderr.strip()
            if stderr_detail:
                err_msg = f"{err_msg}: {stderr_detail}"
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "schema": "fractalpus.live_topology_race.v1",
                        "race_id": None,
                        "evidence_mode": "failed",
                        "winner": None,
                        "error": err_msg,
                        "results": [],
                    },
                    indent=2,
                )
            )
        print(f"error: {err_msg}", file=sys.stderr)
        return 1

    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_text_summary(report))
    if report.get("evidence_mode") != "live" or report.get("winner") is None:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Speculative race CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Race 2+ candidate commands/worktrees in parallel against an objective "
            "oracle command and report the fastest passing candidate."
        )
    )
    parser.add_argument(
        "--candidate",
        dest="candidates",
        action="append",
        default=[],
        help="Candidate spec formatted as 'name::cmd' or 'name::cwd::cmd'. Repeatable (>= 2 required unless --manifest is given).",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Path to a SpeculativeRaceManifestV1 JSON manifest.",
    )
    parser.add_argument(
        "--oracle",
        default=None,
        help="Objective oracle command run in each candidate's cwd only if the candidate exits 0.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-command timeout in seconds (default: 300.0).",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum parallel workers (default: number of candidates).",
    )
    parser.add_argument(
        "--cancel-on-first-pass",
        action="store_true",
        default=False,
        help="Immediately kill losing runner process trees once the first candidate passes.",
    )
    parser.add_argument(
        "--distinguishing-input",
        dest="distinguishing_inputs",
        action="append",
        default=[],
        help="S* distinguishing check command to break ties between divergent passing candidates. Repeatable.",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the structured JSON receipt atomically.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arg_list = list(sys.argv[1:] if argv is None else argv)
    if arg_list and arg_list[0] == "frontier":
        return dispatch_frontier_cli(arg_list[1:])
    parser = build_parser()
    args = parser.parse_args(arg_list)

    try:
        if args.manifest:
            manifest_path = Path(args.manifest).resolve()
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            receipt = run_manifest_race(
                manifest,
                timeout_override=args.timeout,
                max_workers_override=args.max_workers,
                cancel_on_first_pass_override=True if args.cancel_on_first_pass else None,
            )
        else:
            timeout = 300.0 if args.timeout is None else args.timeout
            if len(args.candidates) < 2:
                raise ValueError("At least 2 --candidate arguments are required.")
            if timeout <= 0:
                raise ValueError("--timeout must be > 0.")

            specs = [parse_candidate_spec(raw) for raw in args.candidates]
            receipt = run_race(
                candidates=specs,
                oracle_command=args.oracle,
                timeout=timeout,
                max_workers=args.max_workers,
                cancel_on_first_pass=args.cancel_on_first_pass,
                distinguishing_inputs=args.distinguishing_inputs or None,
            )
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if receipt.get("error"):
        print(receipt["error"], file=sys.stderr)

    if args.json_out:
        storage_io.atomic_write_json(Path(args.json_out), receipt, indent=2, sort_keys=True)

    print(json.dumps(receipt, indent=2))
    if (
        receipt.get("winner") is None
        or receipt.get("evidence_mode") in {"failed", "incomplete"}
        or receipt.get("oracle_tampered")
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
