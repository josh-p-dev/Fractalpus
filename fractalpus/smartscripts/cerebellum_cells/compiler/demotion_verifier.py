"""Local zero-cost demotion equivalence verification."""

from __future__ import annotations

import copy
import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    TrajectoryStep,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .constants import (
    _EXTERNAL_POST_RE,
    _LOGIN_CREDENTIAL_RE,
    _SECRET_PATTERN_SPECS,
    EXECUTION_KIND_LOCAL,
    _facade_attr,
)
from .demotion_compiler import ActionSpaceDemotionCompiler
from .demotion_rules import _FORBIDDEN_FS_PATH_RE, DemotionMatch
from .safety_motifs import (
    _evaluate_step_postconditions,
    _step_text_blob,
    check_tier_b_compilation_safety,
)

# ---------------------------------------------------------------------------
# Demotion Equivalence Verification (Local Zero-Cost)
# ---------------------------------------------------------------------------

_EQ_EPHEMERAL_OUTPUT_KEYS: frozenset[str] = frozenset(
    {
        "elapsed_ms",
        "latency_ms",
        "duration_ms",
        "timestamp",
        "timestamp_utc",
        "started_at",
        "finished_at",
        "skipped_gui_step",
    }
)

_PYTEST_COUNT = r"\d+ (?:passed|failed|skipped|deselected|xfailed|xpassed|warnings?|errors?|rerun)"
_PYTEST_SUMMARY_DURATION_RE = re.compile(
    rf"^([= \t]*(?:no tests ran|{_PYTEST_COUNT}(?:, {_PYTEST_COUNT})*) in )"
    r"\d+\.\d+s(?: \(\d+:\d{2}:\d{2}\))?(?=[= \t]*\r?$)",
    re.MULTILINE,
)

_EQ_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:\brm\s+-[^\s]*r[^\s]*f|\brm\s+-[^\s]*f[^\s]*r|"
    r"\bgit\s+push\b[^\n]*--force|\bgit\s+push\b[^\n]*\s-f(?:\s|$)|"
    r"--no-verify|\bgit\s+reset\s+--hard|\brmdir\s+/s|"
    r"\bshutil\.rmtree|\bRemove-Item\b[^\n]*-Recurse|"
    r"\bdel\s+/[sqf]|\bformat\s+[A-Za-z]:|\bmkfs\b|\bdrop\s+table\b)",
    re.IGNORECASE,
)

_EQ_SHELL_INJECTION_RE = re.compile(r"(?:;|&&|\|\||\||`|\$\(|\n|\r|\x00)")


@dataclass
class DemotionEquivalenceReceipt:
    """Receipt proving (or refuting) observable equivalence of GUI vs demoted steps."""

    equivalent: bool
    execution_kind: str = EXECUTION_KIND_LOCAL
    workspace_dir: str = ""
    gui_steps_count: int = 0
    demoted_steps_count: int = 0
    gui_file_hashes: dict[str, str] = field(default_factory=dict)
    demoted_file_hashes: dict[str, str] = field(default_factory=dict)
    gui_dir_entries: list[str] = field(default_factory=list)
    demoted_dir_entries: list[str] = field(default_factory=list)
    gui_exit_codes: list[int] = field(default_factory=list)
    demoted_exit_codes: list[int] = field(default_factory=list)
    gui_outputs: list[dict[str, Any]] = field(default_factory=list)
    demoted_outputs: list[dict[str, Any]] = field(default_factory=list)
    postconditions_passed: bool = True
    blocked_reasons: list[str] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "equivalent": bool(self.equivalent),
            "execution_kind": str(self.execution_kind),
            "workspace_dir": str(self.workspace_dir),
            "gui_steps_count": int(self.gui_steps_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "gui_file_hashes": dict(self.gui_file_hashes),
            "demoted_file_hashes": dict(self.demoted_file_hashes),
            "gui_dir_entries": list(self.gui_dir_entries),
            "demoted_dir_entries": list(self.demoted_dir_entries),
            "gui_exit_codes": [int(c) for c in self.gui_exit_codes],
            "demoted_exit_codes": [int(c) for c in self.demoted_exit_codes],
            "gui_outputs": copy.deepcopy(self.gui_outputs),
            "demoted_outputs": copy.deepcopy(self.demoted_outputs),
            "postconditions_passed": bool(self.postconditions_passed),
            "blocked_reasons": list(self.blocked_reasons),
            "mismatches": list(self.mismatches),
            "elapsed_ms": float(self.elapsed_ms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemotionEquivalenceReceipt:
        raw_equivalent = data.get("equivalent", False)
        if not isinstance(raw_equivalent, bool):
            raise ValueError(f"equivalent must be a bool, got {type(raw_equivalent).__name__}")
        raw_postconditions = data.get("postconditions_passed", False)
        if not isinstance(raw_postconditions, bool):
            raise ValueError(
                f"postconditions_passed must be a bool, got {type(raw_postconditions).__name__}"
            )
        elapsed_ms = float(data.get("elapsed_ms", 0.0))
        if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
            raise ValueError(f"elapsed_ms must be finite and non-negative, got {elapsed_ms!r}")
        return cls(
            equivalent=raw_equivalent,
            execution_kind=str(data.get("execution_kind", EXECUTION_KIND_LOCAL)),
            workspace_dir=str(data.get("workspace_dir", "")),
            gui_steps_count=int(data.get("gui_steps_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            gui_file_hashes={str(k): str(v) for k, v in (data.get("gui_file_hashes") or {}).items()},
            demoted_file_hashes={str(k): str(v) for k, v in (data.get("demoted_file_hashes") or {}).items()},
            gui_dir_entries=[str(x) for x in (data.get("gui_dir_entries") or [])],
            demoted_dir_entries=[str(x) for x in (data.get("demoted_dir_entries") or [])],
            gui_exit_codes=[int(c) for c in (data.get("gui_exit_codes") or [])],
            demoted_exit_codes=[int(c) for c in (data.get("demoted_exit_codes") or [])],
            gui_outputs=copy.deepcopy(list(data.get("gui_outputs") or [])),
            demoted_outputs=copy.deepcopy(list(data.get("demoted_outputs") or [])),
            postconditions_passed=raw_postconditions,
            blocked_reasons=[str(r) for r in (data.get("blocked_reasons") or [])],
            mismatches=[str(m) for m in (data.get("mismatches") or [])],
            elapsed_ms=elapsed_ms,
        )


def _snapshot_workspace(ws: Path) -> tuple[dict[str, str], list[str]]:
    """Compute sorted relative file SHA-256 hashes and directory entries (excluding .git)."""
    file_hashes: dict[str, str] = {}
    dir_entries: list[str] = []
    if not ws.exists():
        return file_hashes, dir_entries
    for root, dirs, files in os.walk(ws):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        root_path = Path(root)
        rel_root = root_path.relative_to(ws)
        for dname in dirs:
            rel_d = (rel_root / dname).as_posix() if rel_root != Path(".") else dname
            dir_entries.append(f"{rel_d}/")
        for fname in sorted(files):
            fpath = root_path / fname
            rel_f = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            dir_entries.append(rel_f)
            try:
                digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
                file_hashes[rel_f] = digest
            except OSError:
                file_hashes[rel_f] = "<unreadable>"
    dir_entries.sort()
    return file_hashes, dir_entries


def _normalize_ephemeral_text(value: str) -> str:
    """Ignore pytest summary runtimes while preserving durations in application output."""
    return _PYTEST_SUMMARY_DURATION_RE.sub(r"\1<duration>", value)


def _strip_ephemeral_output(output: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in output.items():
        ks = str(k)
        if ks in _EQ_EPHEMERAL_OUTPUT_KEYS:
            continue
        if isinstance(v, Mapping):
            cleaned[ks] = _strip_ephemeral_output(v)
        elif ks in {"stdout", "stderr"} and isinstance(v, str):
            cleaned[ks] = _normalize_ephemeral_text(v)
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned


def _check_path_in_workspace(raw_path: str, workspace_dir: Path | None) -> list[str]:
    reasons: list[str] = []
    if "\x00" in raw_path:
        reasons.append("null_byte_in_path")
        return reasons
    if _EQ_SHELL_INJECTION_RE.search(raw_path):
        reasons.append("shell_injection_in_path")
    norm = raw_path.replace("\\", "/")
    segments = [seg for seg in norm.split("/") if seg]
    if any(seg == ".." for seg in segments):
        reasons.append(f"path_traversal:{norm}")
    if _FORBIDDEN_FS_PATH_RE.search(norm):
        reasons.append(f"secret_path:{norm}")
    for pat, pat_reason in _SECRET_PATTERN_SPECS:
        if pat.search(norm):
            reasons.append(f"secret_path:{pat_reason}")
    is_abs = Path(raw_path).is_absolute() or bool(re.match(r"^[A-Za-z]:[/\\]", raw_path))
    if is_abs and not raw_path.strip().startswith("{{"):
        if workspace_dir is None:
            reasons.append(f"absolute_path_escape:{norm}")
        else:
            try:
                Path(raw_path).resolve().relative_to(workspace_dir.resolve())
            except ValueError:
                reasons.append(f"absolute_path_escape:{norm}")
    return reasons


def _check_step_equivalence_safety(
    step: TrajectoryStep,
    workspace_dir: Path | None,
) -> list[str]:
    """Fail-closed safety checks before executing any step in equivalence verification."""
    reasons: list[str] = []
    is_blk, blk_reason = check_tier_b_compilation_safety(step)
    if is_blk:
        reasons.append(f"tier_b_blocked:{blk_reason}")

    # Explicit login/external-post check on step text blob as belt-and-suspenders.
    blob = _step_text_blob(step)
    if _LOGIN_CREDENTIAL_RE.search(blob):
        reasons.append("tier_b_login_or_credential")
    if _EXTERNAL_POST_RE.search(blob):
        reasons.append("tier_b_external_post")

    # Check paths in params and anchors.
    for key in ("path", "file_path", "source_path", "target_path", "cwd", "repo_path"):
        val = step.params.get(key)
        if isinstance(val, str) and val.strip() and not val.strip().startswith("{{"):
            reasons.extend(_check_path_in_workspace(val.strip(), workspace_dir))
    if step.cli_anchor is not None and step.cli_anchor.cwd_pattern:
        cwd_p = step.cli_anchor.cwd_pattern.strip()
        if cwd_p and cwd_p != "." and not cwd_p.startswith("{{"):
            reasons.extend(_check_path_in_workspace(cwd_p, workspace_dir))

    # Check commands / typed text / argv for injection, destructive ops, secret paths.
    cmd_candidates: list[str] = []
    if step.cli_anchor is not None and step.cli_anchor.argv:
        cmd_candidates.append(" ".join(str(a) for a in step.cli_anchor.argv))
        for arg in step.cli_anchor.argv:
            arg_s = str(arg)
            if _EQ_SHELL_INJECTION_RE.search(arg_s):
                reasons.append("shell_injection_in_argv")
            if arg_s.startswith("-") and arg_s.lower() == "--no-verify":
                reasons.append("destructive_command:hook_bypass_no_verify")
            if any(seg == ".." for seg in arg_s.replace("\\", "/").split("/")):
                reasons.append(f"path_traversal_in_argv:{arg_s}")
            if _FORBIDDEN_FS_PATH_RE.search(arg_s.replace("\\", "/")):
                reasons.append(f"secret_path_in_argv:{arg_s}")
    for key in ("command", "cmd"):
        val = step.params.get(key)
        if isinstance(val, str) and val.strip():
            cmd_candidates.append(val.strip())
    if step.modality == "desktop" and step.action == "type":
        typed = step.params.get("text")
        if isinstance(typed, str) and typed.strip():
            if _EQ_DESTRUCTIVE_CMD_RE.search(typed):
                reasons.append("destructive_command_in_typed_text")
            if _EQ_SHELL_INJECTION_RE.search(typed):
                reasons.append("shell_injection_in_typed_text")
            if _FORBIDDEN_FS_PATH_RE.search(typed.replace("\\", "/")):
                reasons.append(f"secret_path_in_typed_text:{typed}")
            if any(seg == ".." for seg in typed.replace("\\", "/").split("/")):
                reasons.append(f"path_traversal_in_typed_text:{typed}")
    argv_param = step.params.get("argv")
    if isinstance(argv_param, (list, tuple)):
        cmd_candidates.append(" ".join(str(a) for a in argv_param))
        for arg in argv_param:
            arg_s = str(arg)
            if _EQ_SHELL_INJECTION_RE.search(arg_s):
                reasons.append("shell_injection_in_argv")

    for cmd_s in cmd_candidates:
        if _EQ_DESTRUCTIVE_CMD_RE.search(cmd_s):
            reasons.append(f"destructive_command:{cmd_s[:80]}")
        if _EQ_SHELL_INJECTION_RE.search(cmd_s):
            reasons.append(f"shell_injection:{cmd_s[:80]}")
        if _FORBIDDEN_FS_PATH_RE.search(cmd_s.replace("\\", "/")):
            reasons.append("secret_path_in_command")

    # Deduplicate preserving order.
    deduped: list[str] = []
    seen: set[str] = set()
    for r in reasons:
        if r not in seen:
            seen.add(r)
            deduped.append(r)
    return deduped


def _resolve_safe_ws_path(ws: Path, raw_path: str) -> Path:
    """Resolve ``raw_path`` strictly inside ``ws``."""
    ws_resolved = ws.resolve()
    candidate = Path(raw_path)
    target = (candidate if candidate.is_absolute() else (ws_resolved / candidate)).resolve()
    try:
        target.relative_to(ws_resolved)
    except ValueError as exc:
        raise CerebellumError(f"Path escapes isolated workspace: {raw_path!r}") from exc
    return target


def _safe_run_argv(argv: list[str], cwd: Path) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return {
            "exit_code": int(proc.returncode),
            "ok": proc.returncode == 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except Exception as exc:
        return {
            "exit_code": 1,
            "ok": False,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
        }


def _default_safe_step_executor(step: TrajectoryStep, ws: Path) -> dict[str, Any]:
    """Built-in safe real FS/CLI executor for equivalence verification inside an isolated workspace."""
    if step.modality == "fs":
        action = step.action
        if action in {"fs_read", "fs_write", "fs_list", "fs_stat"}:
            raw_path = str(step.params.get("path") or step.params.get("file_path") or ".").strip()
            target = _resolve_safe_ws_path(ws, raw_path)
            rel = target.relative_to(ws.resolve()).as_posix()
            if action == "fs_read":
                if not target.is_file():
                    return {"exit_code": 1, "ok": False, "error": f"file_not_found:{rel}", "path": rel}
                data = target.read_bytes()
                return {
                    "exit_code": 0,
                    "ok": True,
                    "path": rel,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "content": data.decode("utf-8", errors="replace"),
                }
            if action == "fs_write":
                content = step.params.get("content")
                if content is None:
                    return {"exit_code": 1, "ok": False, "error": "missing_content", "path": rel}
                raw_bytes = content if isinstance(content, bytes) else str(content).encode("utf-8")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw_bytes)
                return {
                    "exit_code": 0,
                    "ok": True,
                    "path": rel,
                    "bytes_written": len(raw_bytes),
                    "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                }
            if action == "fs_list":
                if not target.is_dir():
                    return {"exit_code": 1, "ok": False, "error": f"dir_not_found:{rel}", "path": rel}
                entries = sorted(p.name for p in target.iterdir())
                return {"exit_code": 0, "ok": True, "path": rel, "entries": entries}
            # fs_stat
            if not target.exists():
                return {"exit_code": 1, "ok": False, "exists": False, "path": rel}
            st = target.stat()
            return {
                "exit_code": 0,
                "ok": True,
                "exists": True,
                "path": rel,
                "is_file": target.is_file(),
                "is_dir": target.is_dir(),
                "size": int(st.st_size),
            }
        if action == "data_transfer":
            src_raw = str(step.params.get("source_path") or "").strip()
            dst_raw = str(step.params.get("target_path") or "").strip()
            if src_raw and dst_raw:
                src_p = _resolve_safe_ws_path(ws, src_raw)
                dst_p = _resolve_safe_ws_path(ws, dst_raw)
                if not src_p.is_file():
                    return {"exit_code": 1, "ok": False, "error": f"source_not_found:{src_raw}"}
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                data = src_p.read_bytes()
                dst_p.write_bytes(data)
                return {
                    "exit_code": 0,
                    "ok": True,
                    "bytes_transferred": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            return {"exit_code": 0, "ok": True, "skipped_gui_step": True}

    if step.modality == "cli" and step.action == "exec":
        argv_raw = (
            step.cli_anchor.argv
            if (step.cli_anchor is not None and step.cli_anchor.argv)
            else step.params.get("argv")
        )
        if not isinstance(argv_raw, (list, tuple)) or not argv_raw:
            return {"exit_code": 1, "ok": False, "error": "missing_argv"}
        argv = [str(a) for a in argv_raw]
        cwd_raw = (
            step.cli_anchor.cwd_pattern
            if (step.cli_anchor is not None and step.cli_anchor.cwd_pattern)
            else str(step.params.get("cwd") or ".")
        )
        cwd_path = _resolve_safe_ws_path(ws, cwd_raw) if cwd_raw not in {"", "."} else ws
        run_argv = _facade_attr("_safe_run_argv", _safe_run_argv)
        return run_argv(argv, cwd_path)

    return {"exit_code": 0, "ok": True, "skipped_gui_step": True}


def _coerce_exit_code(raw: Mapping[str, Any]) -> int:
    if "exit_code" in raw:
        val = raw["exit_code"]
        if isinstance(val, bool):
            raise ValueError("exit_code must be an int, not bool")
        return int(val)
    return 0 if raw.get("ok", True) else 1


def _execute_gui_sequence_default(
    steps: Sequence[TrajectoryStep],
    ws: Path,
) -> tuple[list[int], list[dict[str, Any]], bool]:
    """Execute GUI steps using the same safe real FS/CLI semantics via existing demotion rules."""
    compiler = ActionSpaceDemotionCompiler()
    exit_codes: list[int] = []
    outputs: list[dict[str, Any]] = []
    post_ok = True
    idx = 0
    n = len(steps)
    while idx < n:
        step = steps[idx]
        matched: DemotionMatch | None = None
        if step.modality == "desktop":
            dummy_blocked: list[dict[str, Any]] = []
            for rule in compiler.rules:
                cand = rule.matcher(steps, idx, dummy_blocked)
                if cand is not None:
                    matched = cand
                    break
        if matched is not None:
            res = _default_safe_step_executor(matched.demoted_step, ws)
            idx = matched.end_index
        else:
            res = _default_safe_step_executor(step, ws)
            idx += 1
        ec = _coerce_exit_code(res)
        exit_codes.append(ec)
        cleaned = _strip_ephemeral_output(res)
        if not res.get("skipped_gui_step"):
            outputs.append(cleaned)
        if step.postconditions:
            violations = _evaluate_step_postconditions(step, {}, res)
            if violations:
                post_ok = False
    return exit_codes, outputs, post_ok


class DemotionEquivalenceVerifier:
    """Verifies real observable equivalence between GUI and demoted step sequences."""

    def verify(
        self,
        gui_steps: Sequence[TrajectoryStep],
        demoted_steps: Sequence[TrajectoryStep],
        *,
        workspace_dir: Path | str | None = None,
        gui_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
        demoted_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
    ) -> DemotionEquivalenceReceipt:
        t0 = time.perf_counter()
        ws_path = Path(workspace_dir) if workspace_dir is not None else None
        ws_str = str(ws_path) if ws_path is not None else ""

        if not gui_steps or not demoted_steps:
            return DemotionEquivalenceReceipt(
                equivalent=False,
                execution_kind=EXECUTION_KIND_LOCAL,
                workspace_dir=ws_str,
                gui_steps_count=len(gui_steps),
                demoted_steps_count=len(demoted_steps),
                postconditions_passed=False,
                blocked_reasons=["empty_evidence:missing_steps"],
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 1. Fail-closed safety checks BEFORE touching any workspace or executing anything.
        blocked_reasons: list[str] = []
        for s_idx, step in enumerate(gui_steps):
            for r in _check_step_equivalence_safety(step, ws_path):
                blocked_reasons.append(f"gui[{s_idx}]:{r}")
        for s_idx, step in enumerate(demoted_steps):
            for r in _check_step_equivalence_safety(step, ws_path):
                blocked_reasons.append(f"demoted[{s_idx}]:{r}")

        if blocked_reasons:
            return DemotionEquivalenceReceipt(
                equivalent=False,
                execution_kind=EXECUTION_KIND_LOCAL,
                workspace_dir=ws_str,
                gui_steps_count=len(gui_steps),
                demoted_steps_count=len(demoted_steps),
                postconditions_passed=False,
                blocked_reasons=blocked_reasons,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 2. Execute both sequences inside isolated workspace copies.
        with tempfile.TemporaryDirectory(prefix="fp_dem_eq_") as tmp_root:
            tmp_path = Path(tmp_root)
            gui_ws = tmp_path / "gui_ws"
            dem_ws = tmp_path / "demoted_ws"
            if ws_path is not None and ws_path.is_dir():
                shutil.copytree(ws_path, gui_ws, symlinks=True)
                shutil.copytree(ws_path, dem_ws, symlinks=True)
            else:
                gui_ws.mkdir(parents=True, exist_ok=True)
                dem_ws.mkdir(parents=True, exist_ok=True)

            post_ok = True
            gui_exit_codes: list[int] = []
            gui_outputs: list[dict[str, Any]] = []
            if gui_executor is not None:
                for step in gui_steps:
                    raw = dict(gui_executor(step, gui_ws))
                    gui_exit_codes.append(_coerce_exit_code(raw))
                    if not raw.get("skipped_gui_step"):
                        gui_outputs.append(_strip_ephemeral_output(raw))
                    if step.postconditions:
                        violations = _evaluate_step_postconditions(step, {}, raw)
                        if violations:
                            post_ok = False
            else:
                gui_exit_codes, gui_outputs, gui_post_ok = _execute_gui_sequence_default(gui_steps, gui_ws)
                post_ok = post_ok and gui_post_ok

            dem_exit_codes: list[int] = []
            dem_outputs: list[dict[str, Any]] = []
            exec_dem = demoted_executor or _default_safe_step_executor
            for step in demoted_steps:
                raw = dict(exec_dem(step, dem_ws))
                dem_exit_codes.append(_coerce_exit_code(raw))
                if not raw.get("skipped_gui_step"):
                    dem_outputs.append(_strip_ephemeral_output(raw))
                if step.postconditions:
                    violations = _evaluate_step_postconditions(step, {}, raw)
                    if violations:
                        post_ok = False

            gui_hashes, gui_entries = _snapshot_workspace(gui_ws)
            dem_hashes, dem_entries = _snapshot_workspace(dem_ws)

        # 3. Strict post-state comparison.
        mismatches: list[str] = []
        if gui_hashes != dem_hashes:
            gui_keys = set(gui_hashes.keys())
            dem_keys = set(dem_hashes.keys())
            for k in sorted(gui_keys - dem_keys):
                mismatches.append(f"file_missing_in_demoted:{k}")
            for k in sorted(dem_keys - gui_keys):
                mismatches.append(f"file_extra_in_demoted:{k}")
            for k in sorted(gui_keys & dem_keys):
                if gui_hashes[k] != dem_hashes[k]:
                    mismatches.append(f"file_hash_mismatch:{k}")
        if gui_entries != dem_entries:
            mismatches.append("dir_entries_mismatch")
        if gui_exit_codes != dem_exit_codes:
            mismatches.append(f"exit_codes_mismatch:gui={gui_exit_codes}:demoted={dem_exit_codes}")
        if gui_outputs != dem_outputs:
            mismatches.append("outputs_mismatch")
        if not post_ok:
            mismatches.append("postconditions_failed")

        return DemotionEquivalenceReceipt(
            equivalent=len(mismatches) == 0,
            execution_kind=EXECUTION_KIND_LOCAL,
            workspace_dir=ws_str,
            gui_steps_count=len(gui_steps),
            demoted_steps_count=len(demoted_steps),
            gui_file_hashes=gui_hashes,
            demoted_file_hashes=dem_hashes,
            gui_dir_entries=gui_entries,
            demoted_dir_entries=dem_entries,
            gui_exit_codes=gui_exit_codes,
            demoted_exit_codes=dem_exit_codes,
            gui_outputs=gui_outputs,
            demoted_outputs=dem_outputs,
            postconditions_passed=post_ok,
            blocked_reasons=[],
            mismatches=mismatches,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )


def verify_demotion_equivalence(
    gui_steps: Sequence[TrajectoryStep],
    demoted_steps: Sequence[TrajectoryStep],
    *,
    workspace_dir: Path | str | None = None,
    gui_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
    demoted_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
) -> DemotionEquivalenceReceipt:
    """Convenience helper wrapping :class:`DemotionEquivalenceVerifier`."""
    return DemotionEquivalenceVerifier().verify(
        gui_steps,
        demoted_steps,
        workspace_dir=workspace_dir,
        gui_executor=gui_executor,
        demoted_executor=demoted_executor,
    )


__all__ = [
    "_EQ_DESTRUCTIVE_CMD_RE",
    "_EQ_EPHEMERAL_OUTPUT_KEYS",
    "_EQ_SHELL_INJECTION_RE",
    "DemotionEquivalenceReceipt",
    "DemotionEquivalenceVerifier",
    "_check_path_in_workspace",
    "_check_step_equivalence_safety",
    "_default_safe_step_executor",
    "_execute_gui_sequence_default",
    "_resolve_safe_ws_path",
    "_safe_run_argv",
    "_snapshot_workspace",
    "_strip_ephemeral_output",
    "verify_demotion_equivalence",
]
