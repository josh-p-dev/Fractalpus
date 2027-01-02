"""Autonomic Live WAL Trajectory Auto-Miner -> SmartScript v2 Shadow-Verify & Graduation Pipeline.

Pure Python 3.10+ stdlib module ($0 local execution, zero external deps).
Composes existing SmartScripts APIs:
- ``native_wal_motif_miner.mine_wal_motifs`` for session-bounded Bucket-A motif discovery.
- ``compiler.SmartScriptManifest`` / ``SmartScriptStep`` / ``validate_step_safety`` for
  SHA-256-sealed ``smartscripts.v2`` compilation.
- ``runtime.update_capability_index`` for healthy store index updates.
- ``ledger_bridge.record_seed_lifecycle_events`` / ``record_execution_outcome`` for
  deduplicated capability ledger receipts.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.compiler import (
    DEFAULT_FRACTALPUS_VERSION_COMPAT,
    SEMVER_3_1_0,
    SEMVER_4_0_0,
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.cutover_receipts import execute_atomic_cutover
from fractalpus.smartscripts.ledger_bridge import (
    record_execution_outcome,
    record_seed_lifecycle_events,
)
from fractalpus.smartscripts.native_wal_motif_miner import (
    BUCKET_A_SAFE,
    DEFAULT_MAX_LEN,
    DEFAULT_MIN_LEN,
    DEFAULT_MIN_OCCURRENCES,
    DEFAULT_PROMOTION_MIN_SESSIONS,
    MinedMotif,
    load_unified_wal_events,
    load_wal_events,
    mine_wal_motifs,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_FRACTALPUS_VERSION_COMPAT",
    "SEMVER_3_1_0",
    "SEMVER_4_0_0",
    "CrystallizationReceipt",
    "CrystallizationReport",
    "GraduatedSkillReceipt",
    "GraduationPipelineReport",
    "LiveTrajectory",
    "ReplayExecutionReceipt",
    "ScrubReport",
    "ShadowVerifyResult",
    "compute_trajectory_sha256",
    "crystallize_live_trajectories",
    "mine_and_graduate",
    "normalize_trajectory_steps",
    "replay_graduated_skill",
    "scrub_trajectory_steps",
    "scrub_trajectory_text",
    "shadow_verify_skill",
    "validate_graduation_promotion_gate",
    "verify_zero_leaks",
]

logger = logging.getLogger(__name__)

_VALID_RECEIPT_STATUSES: frozenset[str] = frozenset(
    {"graduated", "already_graduated", "rolled_back", "skipped", "failed"}
)
_UNHEALTHY_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _split_command_argv(command: str) -> list[str]:
    """Parse a command string into an explicit argv list without invoking a shell."""
    text = str(command or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        parts = text.split()
    cleaned: list[str] = []
    for part in parts:
        p = part.strip()
        if len(p) >= 2 and p[0] == p[-1] and p[0] in {"'", '"'}:
            p = p[1:-1]
        if p:
            cleaned.append(p)
    return cleaned


def _run_argv(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_sec: float,
) -> tuple[int, str, str, str]:
    """Run an explicit argv list silently with no shell. Returns (rc, stdout, stderr, err)."""
    if not argv:
        return -1, "", "", "empty command argv"
    if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0.0:
        return -1, "", "", f"timeout_sec must be a finite positive number, got {timeout_sec!r}"
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "timeout": max(0.1, float(timeout_sec)),
        "shell": False,
    }
    try:
        proc = subprocess.run(list(argv), check=False, **kwargs, **windows_silent_subprocess_kwargs())
        return int(proc.returncode), proc.stdout or "", proc.stderr or "", ""
    except subprocess.TimeoutExpired:
        return -1, "", "", f"timeout after {timeout_sec}s"
    except OSError as exc:
        return -1, "", "", str(exc)


def _generate_executable_script(
    *,
    skill_id: str,
    version: int,
    motif_sha256: str,
    step_argvs: list[list[str]],
) -> str:
    """Emit a standalone pure-stdlib executable SmartScript v2 Python module."""
    lines = [
        f'"""Auto-graduated SmartScript v2: {skill_id} (v{version}).',
        "",
        "Pure Python 3.10+ stdlib; explicit argv lists; shell=False.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import json",
        "import subprocess",
        "import sys",
        "from pathlib import Path",
        "",
        f"SKILL_ID: str = {skill_id!r}",
        f"VERSION: int = {int(version)}",
        f"MOTIF_SHA256: str = {motif_sha256!r}",
        f"COMPILER_ABI: str = {'smartscripts.v2'!r}",
        f"STEP_ARGVS: list[list[str]] = {step_argvs!r}",
        "",
        "",
        "def main() -> int:",
        "    exit_codes: list[int] = []",
        "    kwargs: dict[str, object] = {",
        '        "capture_output": True,',
        '        "text": True,',
        '        "shell": False,',
        "    }",
        '    if sys.platform == "win32":',
        '        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))',
        '        kwargs["creationflags"] = flags',
        "    cwd = str(Path.cwd())",
        "    for argv in STEP_ARGVS:",
        "        try:",
        '            proc = subprocess.run(argv, cwd=cwd, **kwargs)  # type: ignore[arg-type]',
        "            rc = int(proc.returncode)",
        "            if proc.stdout:",
        "                sys.stdout.write(proc.stdout)",
        "            if proc.stderr:",
        "                sys.stderr.write(proc.stderr)",
        "        except OSError as exc:",
        "            rc = -1",
        '            sys.stderr.write(f"{exc}\\n")',
        "        exit_codes.append(rc)",
        "        if rc != 0:",
        "            return rc",
        '    sys.stdout.write(json.dumps({"skill_id": SKILL_ID, "version": VERSION, "exit_codes": exit_codes}) + "\\n")',
        "    return 0",
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(main())",
        "",
    ]
    source = "\n".join(lines)
    ast.parse(source)
    return source


def _check_already_graduated(
    store_root: Path,
    skill_id: str,
    motif_sha256: str,
) -> tuple[bool, int, str, Path, Path]:
    """Check whether ``store_root / skill_id`` already holds a healthy version for ``motif_sha256``."""
    skill_dir = store_root / skill_id
    active = _safe_read_json(skill_dir / "active.json")
    if not active:
        return False, 0, "", skill_dir / "v1.manifest.json", skill_dir / "v1.py"
    version = active.get("active_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        return False, 0, "", skill_dir / "v1.manifest.json", skill_dir / "v1.py"

    health = _safe_read_json(skill_dir / "health.json") or {}
    health_state = str(health.get("state") or "healthy").strip().lower()
    if health_state in _UNHEALTHY_STATES:
        return False, version, "", skill_dir / f"v{version}.manifest.json", skill_dir / f"v{version}.py"

    manifest_path = skill_dir / f"v{version}.manifest.json"
    script_path = skill_dir / f"v{version}.py"
    manifest = _safe_read_json(manifest_path)
    if not manifest or not script_path.is_file():
        return False, version, "", manifest_path, script_path

    recorded_motif = str(manifest.get("motif_sha256") or "")
    source_ids = manifest.get("source_trajectory_ids") or []
    matches_motif = (recorded_motif == motif_sha256) or (motif_sha256 in source_ids)
    if not matches_motif:
        return False, version, "", manifest_path, script_path

    script_sha = _sha256_text(script_path.read_text(encoding="utf-8"))
    expected_sha = str(manifest.get("script_sha256") or "")
    if not expected_sha or script_sha != expected_sha:
        return False, version, "", manifest_path, script_path

    return True, version, script_sha, manifest_path, script_path


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ShadowVerifyResult:
    """Outcome of shadow-verifying a compiled SmartScript against live commands."""

    passed: bool
    skill_id: str
    version: int
    script_sha256: str
    live_exit_codes: list[int] = field(default_factory=list)
    shadow_exit_codes: list[int] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    rolled_back: bool = False
    error: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "skill_id": str(self.skill_id),
            "version": int(self.version),
            "script_sha256": str(self.script_sha256),
            "live_exit_codes": [int(c) for c in self.live_exit_codes],
            "shadow_exit_codes": [int(c) for c in self.shadow_exit_codes],
            "mismatches": [str(m) for m in self.mismatches],
            "rolled_back": bool(self.rolled_back),
            "error": str(self.error),
            "duration_ms": float(self.duration_ms),
        }


@dataclass
class GraduatedSkillReceipt:
    """Per-motif graduation receipt emitted by ``mine_and_graduate``."""

    skill_id: str
    motif_sha256: str
    version: int
    script_sha256: str
    manifest_path: str
    script_path: str
    status: str
    occurrences: int
    distinct_sessions: int
    shadow_verify: ShadowVerifyResult | None = None
    ledger_recorded: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": str(self.skill_id),
            "motif_sha256": str(self.motif_sha256),
            "version": int(self.version),
            "script_sha256": str(self.script_sha256),
            "manifest_path": str(self.manifest_path),
            "script_path": str(self.script_path),
            "status": str(self.status),
            "occurrences": int(self.occurrences),
            "distinct_sessions": int(self.distinct_sessions),
            "shadow_verify": self.shadow_verify.to_dict() if self.shadow_verify else None,
            "ledger_recorded": bool(self.ledger_recorded),
            "reason": str(self.reason),
        }


@dataclass
class GraduationPipelineReport:
    """Aggregate report returned by ``mine_and_graduate``."""

    wal_path: str
    store_dir: str
    motifs_discovered: int
    motifs_compiled: int
    skills_graduated: int
    skills_already_graduated: int
    skills_rolled_back: int
    skills_failed: int
    receipts: list[GraduatedSkillReceipt] = field(default_factory=list)
    ledger_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "wal_path": str(self.wal_path),
            "store_dir": str(self.store_dir),
            "motifs_discovered": int(self.motifs_discovered),
            "motifs_compiled": int(self.motifs_compiled),
            "skills_graduated": int(self.skills_graduated),
            "skills_already_graduated": int(self.skills_already_graduated),
            "skills_rolled_back": int(self.skills_rolled_back),
            "skills_failed": int(self.skills_failed),
            "receipts": [r.to_dict() for r in self.receipts],
            "ledger_path": str(self.ledger_path),
        }


@dataclass
class ReplayExecutionReceipt:
    """Receipt returned by ``replay_graduated_skill`` ($0 local execution)."""

    skill_id: str
    version: int
    script_sha256: str
    exit_code: int
    ok: bool
    stdout: str
    stderr: str
    cost_usd: float
    duration_ms: float
    ledger_recorded: bool
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": str(self.skill_id),
            "version": int(self.version),
            "script_sha256": str(self.script_sha256),
            "exit_code": int(self.exit_code),
            "ok": bool(self.ok),
            "stdout": str(self.stdout),
            "stderr": str(self.stderr),
            "cost_usd": float(self.cost_usd),
            "duration_ms": float(self.duration_ms),
            "ledger_recorded": bool(self.ledger_recorded),
            "error": str(self.error),
        }


# ---------------------------------------------------------------------------
# Public Functions
# ---------------------------------------------------------------------------


def shadow_verify_skill(
    skill_id: str,
    *,
    store_dir: Path | str,
    expected_commands: Sequence[str],
    cwd: Path | str,
    timeout_sec: float = 30.0,
) -> ShadowVerifyResult:
    """Shadow-verify a compiled skill by executing live commands and compiled script in ``cwd``."""
    if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0.0:
        raise ValueError(f"timeout_sec must be a finite positive number, got {timeout_sec!r}")
    t0 = time.perf_counter_ns()
    store_root = Path(store_dir)
    skill_dir = store_root / skill_id
    run_cwd = Path(cwd)

    active = _safe_read_json(skill_dir / "active.json") or {}
    version = active.get("active_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        version = 1

    manifest_path = skill_dir / f"v{version}.manifest.json"
    script_path = skill_dir / f"v{version}.py"
    if not script_path.is_file():
        return ShadowVerifyResult(
            passed=False,
            skill_id=skill_id,
            version=version,
            script_sha256="",
            mismatches=[f"missing compiled script: {script_path}"],
            rolled_back=False,
            error=f"script not found: {script_path}",
            duration_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
        )

    script_text = script_path.read_text(encoding="utf-8")
    actual_sha = _sha256_text(script_text)
    manifest = _safe_read_json(manifest_path) or {}
    expected_sha = str(manifest.get("script_sha256") or "")
    mismatches: list[str] = []
    if not expected_sha:
        mismatches.append("missing script_sha256 in manifest")
    elif actual_sha != expected_sha:
        mismatches.append(f"script_sha256 mismatch: expected {expected_sha}, got {actual_sha}")

    # Run live commands sequentially.
    live_exit_codes: list[int] = []
    live_error = ""
    for cmd in expected_commands:
        argv = _split_command_argv(cmd)
        rc, _out, _err, err = _run_argv(argv, cwd=run_cwd, timeout_sec=timeout_sec)
        live_exit_codes.append(rc)
        if err and not live_error:
            live_error = err

    # Run compiled SmartScript v2 script.
    shadow_rc, _s_out, s_err, shadow_err = _run_argv(
        [sys.executable, str(script_path)],
        cwd=run_cwd,
        timeout_sec=timeout_sec,
    )
    shadow_exit_codes: list[int] = [shadow_rc]

    if any(rc != 0 for rc in live_exit_codes):
        mismatches.append(f"live command exited non-zero: {live_exit_codes}")
    if shadow_rc != 0:
        mismatches.append(f"shadow script exited non-zero: {shadow_rc}")
    if not mismatches and live_exit_codes and shadow_rc != live_exit_codes[-1]:
        mismatches.append(
            f"exit code mismatch: live={live_exit_codes}, shadow={shadow_exit_codes}"
        )

    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    error_msg = live_error or shadow_err or (s_err.strip() if shadow_rc != 0 else "")
    passed = len(mismatches) == 0

    return ShadowVerifyResult(
        passed=passed,
        skill_id=skill_id,
        version=version,
        script_sha256=actual_sha,
        live_exit_codes=live_exit_codes,
        shadow_exit_codes=shadow_exit_codes,
        mismatches=mismatches,
        rolled_back=False,
        error=error_msg,
        duration_ms=elapsed_ms,
    )


def _is_finite_number(value: Any) -> bool:
    """Return True iff ``value`` is a non-bool int/float and finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def validate_graduation_promotion_gate(
    receipt: Mapping[str, Any] | GraduatedSkillReceipt | CrystallizationReceipt | None,
    *,
    expected_status: str = "graduated",
    min_pass_rate: float = 1.0,
    max_error_rate: float = 0.0,
    require_shadow_verify: bool = True,
    require_canary_receipt: bool = True,
) -> tuple[bool, str]:
    """Fail-closed validation for graduation promotion receipts.

    Rejects unverified promotions, missing canary receipts, non-finite
    thresholds/scores, bool-as-number fields, and stale/mismatched status.
    """
    if not _is_finite_number(min_pass_rate) or not (0.0 <= float(min_pass_rate) <= 1.0):
        return False, "invalid_min_pass_rate_threshold"
    if not _is_finite_number(max_error_rate) or not (0.0 <= float(max_error_rate) <= 1.0):
        return False, "invalid_max_error_rate_threshold"
    if receipt is None:
        return False, "missing_receipt"
    if isinstance(receipt, (GraduatedSkillReceipt, CrystallizationReceipt)):
        data: Mapping[str, Any] = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = receipt
    else:
        return False, "invalid_receipt_type"

    status = data.get("status")
    if not isinstance(status, str) or not status.strip():
        return False, "missing_status"
    if status != expected_status:
        return False, f"status_mismatch:{status}!={expected_status}"

    numeric_fields = (
        "score",
        "confidence",
        "pass_rate",
        "error_rate",
        "threshold",
        "duration_ms",
        "cost_usd",
    )
    for field_name in numeric_fields:
        if field_name in data and data[field_name] is not None:
            val = data[field_name]
            if isinstance(val, bool):
                return False, f"bool_as_number:{field_name}"
            if not _is_finite_number(val):
                return False, f"non_finite_or_non_numeric:{field_name}"

    if "confidence" in data and data["confidence"] is not None:
        conf = float(data["confidence"])
        if not (0.0 <= conf <= 1.0):
            return False, "out_of_range:confidence"

    if "pass_rate" in data and data["pass_rate"] is not None:
        pr = float(data["pass_rate"])
        if not (0.0 <= pr <= 1.0):
            return False, "out_of_range:pass_rate"
        if pr < float(min_pass_rate):
            return False, f"pass_rate_below_threshold:{pr}<{float(min_pass_rate)}"

    if "error_rate" in data and data["error_rate"] is not None:
        er = float(data["error_rate"])
        if not (0.0 <= er <= 1.0):
            return False, "out_of_range:error_rate"
        if er > float(max_error_rate):
            return False, f"error_rate_above_threshold:{er}>{float(max_error_rate)}"

    if require_shadow_verify:
        sv = data.get("shadow_verify")
        if not isinstance(sv, Mapping) or not sv:
            return False, "missing_shadow_verify"
        if sv.get("passed") is not True:
            return False, "shadow_verify_not_passed"
        if sv.get("rolled_back") is True:
            return False, "shadow_verify_rolled_back"
        mismatches = sv.get("mismatches")
        if isinstance(mismatches, (list, tuple)) and len(mismatches) > 0:
            return False, "shadow_verify_has_mismatches"
        if "duration_ms" in sv and sv["duration_ms"] is not None and not _is_finite_number(sv["duration_ms"]):
            return False, "non_finite_shadow_duration_ms"

    if require_canary_receipt:
        cr = data.get("canary_receipt")
        if not isinstance(cr, Mapping) or not cr:
            return False, "missing_canary_receipt"
        if cr.get("rolled_back") is True:
            return False, "canary_receipt_rolled_back"
        if cr.get("passed") is not True and cr.get("recovered") is not True:
            return False, "canary_receipt_not_verified"
        for field_name in numeric_fields:
            if field_name in cr and cr[field_name] is not None:
                cval = cr[field_name]
                if isinstance(cval, bool):
                    return False, f"bool_as_number:canary.{field_name}"
                if not _is_finite_number(cval):
                    return False, f"non_finite_canary_field:{field_name}"
                if field_name in {"confidence", "pass_rate", "error_rate"} and not (
                    0.0 <= float(cval) <= 1.0
                ):
                    return False, f"out_of_range:canary.{field_name}"

    return True, "ok"


def mine_and_graduate(
    wal_path: Path | str,
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    min_len: int = DEFAULT_MIN_LEN,
    max_len: int = DEFAULT_MAX_LEN,
    min_sessions: int = DEFAULT_PROMOTION_MIN_SESSIONS,
    shadow_cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
    deadline: float | None = None,
    post_swap_check: Callable[[Path], bool | tuple[bool, str]] | None = None,
    cutover_receipts_path: Path | str | None = None,
) -> GraduationPipelineReport:
    """Mine Bucket-A motifs from ``wal_path``, compile, shadow-verify, and graduate."""
    if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0.0:
        raise ValueError(f"timeout_sec must be a finite positive number, got {timeout_sec!r}")
    wal_p = Path(wal_path)
    store_root = Path(store_dir)
    store_root.mkdir(parents=True, exist_ok=True)
    repo_p = Path(repo_root)
    verify_cwd = Path(shadow_cwd) if shadow_cwd is not None else repo_p
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else repo_p / ".ops" / "capability_ledger.jsonl"
    )
    cutover_log = (
        Path(cutover_receipts_path)
        if cutover_receipts_path is not None
        else store_root / "cutover_receipts.jsonl"
    )

    mine_result = mine_wal_motifs(
        wal_p,
        min_occurrences=min_occurrences,
        min_len=min_len,
        max_len=max_len,
        emit_receipt=False,
    )
    motifs: list[MinedMotif] = list(mine_result.get("motifs") or [])

    # Best-effort lookup of raw commands from WAL in case templates contain placeholders.
    if wal_p.is_dir():
        events, _stats = load_unified_wal_events(wal_p)
    else:
        events, _stats = load_wal_events(wal_p)
    template_to_raw: dict[str, str] = {}
    for ev in events:
        if ev.template and ev.raw_command and ev.template not in template_to_raw:
            template_to_raw[ev.template] = ev.raw_command

    receipts: list[GraduatedSkillReceipt] = []
    motifs_compiled = 0
    skills_graduated = 0
    skills_already_graduated = 0
    skills_rolled_back = 0
    skills_failed = 0

    for motif in motifs:
        if deadline is not None and time.monotonic() >= deadline:
            break
        motif_timeout_sec = (
            max(0.05, min(float(timeout_sec), deadline - time.monotonic()))
            if deadline is not None
            else float(timeout_sec)
        )
        if isinstance(motif, Mapping):
            motif_sha = str(motif.get("digest_sha256") or "")
            raw_effects = motif.get("effects")
            effects_dict = raw_effects if isinstance(raw_effects, Mapping) else {}
            effect_bucket = str(effects_dict.get("bucket") or "")
            effect_admitted = bool(effects_dict.get("admitted", False))
            session_ids = motif.get("session_ids") or ()
            motif_occurrences = int(motif.get("occurrences") or 0)
            motif_steps = tuple(str(s) for s in (motif.get("steps") or ()))
        else:
            motif_sha = motif.digest_sha256
            effect_bucket = motif.effects.bucket
            effect_admitted = motif.effects.admitted
            session_ids = motif.session_ids
            motif_occurrences = motif.occurrences
            motif_steps = motif.steps
        skill_id = f"wal-motif-{motif_sha[:12]}"
        distinct_sessions = len(set(session_ids))

        if len(motif_steps) < max(1, int(min_len)):
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=0,
                    script_sha256="",
                    manifest_path="",
                    script_path="",
                    status="skipped",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason=f"below_min_steps: {len(motif_steps)} < {min_len}",
                )
            )
            continue

        if distinct_sessions < max(1, int(min_sessions)):
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=0,
                    script_sha256="",
                    manifest_path="",
                    script_path="",
                    status="skipped",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason=f"below_min_sessions: {distinct_sessions} < {min_sessions}",
                )
            )
            continue

        if effect_bucket != BUCKET_A_SAFE or not effect_admitted:
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=0,
                    script_sha256="",
                    manifest_path="",
                    script_path="",
                    status="skipped",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason=f"bucket_rejected: {effect_bucket}",
                )
            )
            continue

        already, active_ver, active_sha, m_path, s_path = _check_already_graduated(
            store_root, skill_id, motif_sha
        )
        if already:
            skills_already_graduated += 1
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=active_ver,
                    script_sha256=active_sha,
                    manifest_path=str(m_path),
                    script_path=str(s_path),
                    status="already_graduated",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason="matching healthy active version exists",
                )
            )
            continue

        # Resolve executable commands for each step.
        commands = [template_to_raw.get(step, step) for step in motif_steps]
        step_argvs = [_split_command_argv(cmd) for cmd in commands]
        if not step_argvs or any(not argv for argv in step_argvs):
            skills_failed += 1
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=0,
                    script_sha256="",
                    manifest_path="",
                    script_path="",
                    status="failed",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason="empty command argv in motif",
                )
            )
            continue

        # Build SmartScriptStep list and validate safety.
        compiled_steps: list[SmartScriptStep] = []
        safety_error = ""
        for idx, argv in enumerate(step_argvs):
            step = SmartScriptStep(
                step_index=idx,
                step_kind="shell",
                modality="cli",
                action=commands[idx],
                params={"argv": argv},
                expected_exit_code=0,
                timeout_s=float(timeout_sec),
            )
            ok, reason = validate_step_safety(step)
            if not ok:
                safety_error = reason
                break
            compiled_steps.append(step)

        if safety_error:
            skills_failed += 1
            receipts.append(
                GraduatedSkillReceipt(
                    skill_id=skill_id,
                    motif_sha256=motif_sha,
                    version=0,
                    script_sha256="",
                    manifest_path="",
                    script_path="",
                    status="failed",
                    occurrences=motif_occurrences,
                    distinct_sessions=distinct_sessions,
                    reason=f"step safety rejected: {safety_error}",
                )
            )
            continue

        # Stage compilation inside a temporary directory so failures never pollute store_dir.
        with tempfile.TemporaryDirectory(
            prefix=f".staging-{skill_id}-", dir=str(store_root)
        ) as staging_root_str:
            staging_root = Path(staging_root_str)
            staging_skill_dir = staging_root / skill_id
            staging_skill_dir.mkdir(parents=True, exist_ok=True)

            script_source = _generate_executable_script(
                skill_id=skill_id,
                version=1,
                motif_sha256=motif_sha,
                step_argvs=step_argvs,
            )
            script_sha = _sha256_text(script_source)

            manifest = SmartScriptManifest(
                skill_id=skill_id,
                workflow_name=skill_id,
                version=1,
                schema_version="2.1",
                manifest_schema_version="2.1",
                compiler_abi="smartscripts.v2",
                fractalpus_version_compat=DEFAULT_FRACTALPUS_VERSION_COMPAT,
                steps=compiled_steps,
                source_trajectory_ids=[motif_sha],
                provenance=PROVENANCE_LIVE,
                compiled_at_utc=_utc_now_iso(),
                script_filename="v1.py",
                script_sha256=script_sha,
            )
            manifest.manifest_sha256 = manifest.compute_sha256()

            manifest_dict = manifest.to_dict()
            manifest_dict["motif_sha256"] = motif_sha

            _atomic_write_text(staging_skill_dir / "v1.py", script_source)
            _atomic_write_text(
                staging_skill_dir / "v1.manifest.json",
                json.dumps(manifest_dict, indent=2, sort_keys=True) + "\n",
            )
            _atomic_write_text(
                staging_skill_dir / "active.json",
                json.dumps(
                    {
                        "skill_id": skill_id,
                        "active_version": 1,
                        "versions": [1],
                        "history": [
                            {
                                "version": 1,
                                "parent_version": None,
                                "reason": "graduated",
                                "timestamp_utc": _utc_now_iso(),
                            }
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )
            motifs_compiled += 1

            sv = shadow_verify_skill(
                skill_id,
                store_dir=staging_root,
                expected_commands=commands,
                cwd=verify_cwd,
                timeout_sec=motif_timeout_sec,
            )

            if not sv.passed:
                sv.rolled_back = True
                skills_rolled_back += 1
                receipts.append(
                    GraduatedSkillReceipt(
                        skill_id=skill_id,
                        motif_sha256=motif_sha,
                        version=1,
                        script_sha256=script_sha,
                        manifest_path="",
                        script_path="",
                        status="rolled_back",
                        occurrences=motif_occurrences,
                        distinct_sessions=distinct_sessions,
                        shadow_verify=sv,
                        ledger_recorded=False,
                        reason="; ".join(sv.mismatches) or sv.error or "shadow verification failed",
                    )
                )
                continue

            # Promote staged skill directory atomically with SHA-256 cutover receipt & rollback.
            target_skill_dir = store_root / skill_id
            cutover = execute_atomic_cutover(
                skill_id,
                staging_dir=staging_skill_dir,
                target_dir=target_skill_dir,
                receipt_path=cutover_log,
                post_swap_check=post_swap_check,
                metadata={
                    "pipeline": "mine_and_graduate",
                    "motif_sha256": motif_sha,
                    "script_sha256": script_sha,
                    "version": 1,
                },
            )
            if cutover.rolled_back:
                sv.rolled_back = True
                skills_rolled_back += 1
                receipts.append(
                    GraduatedSkillReceipt(
                        skill_id=skill_id,
                        motif_sha256=motif_sha,
                        version=1,
                        script_sha256=script_sha,
                        manifest_path="",
                        script_path="",
                        status="rolled_back",
                        occurrences=motif_occurrences,
                        distinct_sessions=distinct_sessions,
                        shadow_verify=sv,
                        ledger_recorded=False,
                        reason=cutover.reason,
                    )
                )
                continue

            _atomic_write_text(
                target_skill_dir / "health.json",
                json.dumps(
                    {
                        "skill_id": skill_id,
                        "version": 1,
                        "state": "healthy",
                        "consecutive_failures": 0,
                        "updated_at_utc": _utc_now_iso(),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )

        # Refresh capability index (fail-open).
        try:
            from fractalpus.smartscripts.runtime import update_capability_index

            update_capability_index(store_root)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("update_capability_index failed for %s: %s", store_root, exc)

        # Record ledger lifecycle receipts (fail-open).
        # Do NOT emit premature live "verified"/"effective" credit before a live invocation.
        ledger_recorded = False
        try:
            seed_res = record_seed_lifecycle_events(
                repo_p,
                [
                    {
                        "skill_id": skill_id,
                        "version": 1,
                        "source": "graduation_pipeline",
                        "enabled": True,
                        "degraded": False,
                        "health_state": "healthy",
                        "motif_sha256": motif_sha,
                        "script_sha256": script_sha,
                        "occurrences": motif_occurrences,
                        "shadow_verified": True,
                    }
                ],
                store_dir=store_root,
                ledger_path=target_ledger,
            )
            ledger_recorded = int(seed_res.get("emitted", 0)) >= 0
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("ledger recording failed for %s: %s", skill_id, exc)
            ledger_recorded = False

        skills_graduated += 1
        receipts.append(
            GraduatedSkillReceipt(
                skill_id=skill_id,
                motif_sha256=motif_sha,
                version=1,
                script_sha256=script_sha,
                manifest_path=str(target_skill_dir / "v1.manifest.json"),
                script_path=str(target_skill_dir / "v1.py"),
                status="graduated",
                occurrences=motif_occurrences,
                distinct_sessions=distinct_sessions,
                shadow_verify=sv,
                ledger_recorded=ledger_recorded,
                reason="shadow verified and promoted",
            )
        )

    return GraduationPipelineReport(
        wal_path=str(wal_p),
        store_dir=str(store_root),
        motifs_discovered=len(motifs),
        motifs_compiled=motifs_compiled,
        skills_graduated=skills_graduated,
        skills_already_graduated=skills_already_graduated,
        skills_rolled_back=skills_rolled_back,
        skills_failed=skills_failed,
        receipts=receipts,
        ledger_path=str(target_ledger),
    )


def replay_graduated_skill(
    skill_id: str,
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    inputs: Mapping[str, Any] | None = None,
    ledger_path: Path | str | None = None,
    cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
) -> ReplayExecutionReceipt:
    """Verify SHA-256 integrity and execute a graduated SmartScript v2 locally at $0 cost."""
    if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0.0:
        raise ValueError(f"timeout_sec must be a finite positive number, got {timeout_sec!r}")
    t0 = time.perf_counter_ns()
    _ = inputs  # reserved for parameterized replay
    store_root = Path(store_dir)
    repo_p = Path(repo_root)
    run_cwd = Path(cwd) if cwd is not None else repo_p
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else repo_p / ".ops" / "capability_ledger.jsonl"
    )

    skill_dir = store_root / skill_id
    active = _safe_read_json(skill_dir / "active.json")
    if not active:
        return ReplayExecutionReceipt(
            skill_id=skill_id,
            version=0,
            script_sha256="",
            exit_code=-1,
            ok=False,
            stdout="",
            stderr="",
            cost_usd=0.0,
            duration_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
            ledger_recorded=False,
            error=f"active.json not found for skill {skill_id!r}",
        )

    version = active.get("active_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        version = 1

    manifest_path = skill_dir / f"v{version}.manifest.json"
    script_path = skill_dir / f"v{version}.py"
    manifest = _safe_read_json(manifest_path)
    if not manifest or not script_path.is_file():
        return ReplayExecutionReceipt(
            skill_id=skill_id,
            version=version,
            script_sha256="",
            exit_code=-1,
            ok=False,
            stdout="",
            stderr="",
            cost_usd=0.0,
            duration_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
            ledger_recorded=False,
            error=f"missing manifest or script for {skill_id!r} v{version}",
        )

    actual_sha = _sha256_text(script_path.read_text(encoding="utf-8"))
    expected_sha = str(manifest.get("script_sha256") or "")
    if not expected_sha or actual_sha != expected_sha:
        return ReplayExecutionReceipt(
            skill_id=skill_id,
            version=version,
            script_sha256=actual_sha,
            exit_code=-1,
            ok=False,
            stdout="",
            stderr="",
            cost_usd=0.0,
            duration_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
            ledger_recorded=False,
            error=f"script_sha256 mismatch: expected {expected_sha}, got {actual_sha}",
        )

    rc, stdout, stderr, err = _run_argv(
        [sys.executable, str(script_path)],
        cwd=run_cwd,
        timeout_sec=timeout_sec,
    )
    duration_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    ok = rc == 0 and not err

    ledger_recorded = False
    try:
        record_execution_outcome(
            repo_p,
            {
                "skill_id": skill_id,
                "version": version,
                "receipt_id": f"replay-{uuid.uuid4().hex[:12]}",
                "execution_mode": "live",
                "success": ok,
                "latency_ms": duration_ms,
                "provenance": PROVENANCE_LIVE,
                "step_outputs": [{"step_index": 0, "exit_code": rc, "skipped": False}],
            },
            ledger_path=target_ledger,
        )
        ledger_recorded = True
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        logger.debug("record_execution_outcome failed for %s: %s", skill_id, exc)
        ledger_recorded = False

    return ReplayExecutionReceipt(
        skill_id=skill_id,
        version=version,
        script_sha256=actual_sha,
        exit_code=rc,
        ok=ok,
        stdout=stdout,
        stderr=stderr,
        cost_usd=0.0,
        duration_ms=duration_ms,
        ledger_recorded=ledger_recorded,
        error=err,
    )


# ---------------------------------------------------------------------------
# Autonomous Trajectory-to-SmartScript v2 Workflow Crystallization
# ---------------------------------------------------------------------------

_REDACTED_SECRET = "<REDACTED_SECRET>"
_USER_HOME_TOKEN = "<USER_HOME>"
_REPO_ROOT_TOKEN = "<REPO_ROOT>"

# Split prefix literals so no secret-like prefix appears verbatim in source.
_PROVIDER_TOKEN_PREFIXES: tuple[str, ...] = (
    "s" + "k-",
    "s" + "k_",
    "p" + "k-",
    "p" + "k_",
    "gh" + "p_",
    "gh" + "o_",
    "gl" + "pat-",
    "xo" + "xb-",
    "xo" + "xp-",
    "AI" + "za",
)

_PROVIDER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(re.escape(prefix) for prefix in _PROVIDER_TOKEN_PREFIXES)
    + r")[A-Za-z0-9_\-]{6,}"
)
_BEARER_TOKEN_RE = re.compile(
    r"\bBearer\s+(?!" + re.escape(_REDACTED_SECRET) + r")[A-Za-z0-9_\-\.=+/]{6,}",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password)\s*([=:])\s*"
    r"(?!" + re.escape(_REDACTED_SECRET) + r")"
    r"(?:\"[^\"]+\"|'[^']+'|[^\s,;\"']+)"
)
_WIN_HOME_RE = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'`]+([\\/])?",
    re.IGNORECASE,
)
_WIN_DRIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]+[^\s\"'`]+",
    re.IGNORECASE,
)
_POSIX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users)/[^/\s\"'`]+(/)?"
)
_SHELL_BOILERPLATE_RE = re.compile(
    r"^\s*(?:(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+(?:-[a-zA-Z]+\s+)*|"
    r"cmd(?:\.exe)?\s+/c\s+|"
    r"(?:bash|sh|zsh)\s+-c\s+|"
    r"(?:set-location|cd|pushd|popd)\s+[^\s;&|]+\s*(?:;|&&)\s*)+",
    re.IGNORECASE,
)


@dataclass
class ScrubReport:
    """Summary of secrets and machine-local paths scrubbed from trajectory data."""

    total_scrubbed: int = 0
    secrets_scrubbed: int = 0
    paths_scrubbed: int = 0
    categories: dict[str, int] = field(default_factory=dict)
    leaks_remaining: int = 0
    clean: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_scrubbed": int(self.total_scrubbed),
            "secrets_scrubbed": int(self.secrets_scrubbed),
            "paths_scrubbed": int(self.paths_scrubbed),
            "categories": {str(k): int(v) for k, v in self.categories.items()},
            "leaks_remaining": int(self.leaks_remaining),
            "clean": bool(self.clean),
        }


def verify_zero_leaks(text: str) -> int:
    """Return count of remaining secret or machine-local path matches in ``text``."""
    raw = str(text or "")
    if not raw:
        return 0
    count = 0
    count += len(_PROVIDER_TOKEN_RE.findall(raw))
    count += len(_BEARER_TOKEN_RE.findall(raw))
    count += len(_KV_SECRET_RE.findall(raw))
    count += len(_WIN_HOME_RE.findall(raw))
    count += len(_POSIX_HOME_RE.findall(raw))
    return count


def scrub_trajectory_text(
    text: str,
    *,
    repo_root: Path | str | None = None,
) -> tuple[str, ScrubReport]:
    """Scrub secrets and machine-local paths from ``text`` and return ``(scrubbed, report)``."""
    scrubbed = str(text or "")
    categories: dict[str, int] = {}
    secrets_scrubbed = 0
    paths_scrubbed = 0

    def _record(category: str, count: int, *, is_secret: bool) -> None:
        nonlocal secrets_scrubbed, paths_scrubbed
        if count <= 0:
            return
        categories[category] = categories.get(category, 0) + count
        if is_secret:
            secrets_scrubbed += count
        else:
            paths_scrubbed += count

    # Scrub optional repo_root first so repo paths inside user homes map to <REPO_ROOT>.
    if repo_root is not None:
        repo_path = Path(repo_root)
        candidates: list[str] = []
        for candidate in (str(repo_path), repo_path.as_posix()):
            trimmed = candidate.rstrip("\\/")
            if trimmed and trimmed not in candidates:
                candidates.append(trimmed)
        candidates.sort(key=len, reverse=True)
        for prefix in candidates:
            repo_re = re.compile(re.escape(prefix), re.IGNORECASE if os.name == "nt" else 0)
            scrubbed, n = repo_re.subn(_REPO_ROOT_TOKEN, scrubbed)
            _record("repo_root", n, is_secret=False)

    # Scrub secrets.
    scrubbed, n = _BEARER_TOKEN_RE.subn(_REDACTED_SECRET, scrubbed)
    _record("bearer_token", n, is_secret=True)

    scrubbed, n = _PROVIDER_TOKEN_RE.subn(_REDACTED_SECRET, scrubbed)
    _record("provider_token", n, is_secret=True)

    scrubbed, n = _KV_SECRET_RE.subn(rf"\1\2{_REDACTED_SECRET}", scrubbed)
    _record("kv_secret", n, is_secret=True)

    # Scrub machine-local user home paths.
    scrubbed, n = _WIN_HOME_RE.subn(
        lambda m: f"{_USER_HOME_TOKEN}/" if m.group(1) else _USER_HOME_TOKEN,
        scrubbed,
    )
    _record("windows_home_path", n, is_secret=False)

    scrubbed, n = _POSIX_HOME_RE.subn(
        lambda m: f"{_USER_HOME_TOKEN}/" if m.group(1) else _USER_HOME_TOKEN,
        scrubbed,
    )
    _record("posix_home_path", n, is_secret=False)

    leaks_remaining = verify_zero_leaks(scrubbed)
    report = ScrubReport(
        total_scrubbed=secrets_scrubbed + paths_scrubbed,
        secrets_scrubbed=secrets_scrubbed,
        paths_scrubbed=paths_scrubbed,
        categories=categories,
        leaks_remaining=leaks_remaining,
        clean=(leaks_remaining == 0),
    )
    return scrubbed, report


def _extract_step_command(step: str | Mapping[str, Any]) -> str:
    if isinstance(step, Mapping):
        val = step.get("command") or step.get("action") or ""
        return str(val)
    return str(step or "")


def _merge_scrub_reports(reports: Sequence[ScrubReport], *, leaks_remaining: int) -> ScrubReport:
    total_scrubbed = 0
    secrets_scrubbed = 0
    paths_scrubbed = 0
    categories: dict[str, int] = {}
    for rep in reports:
        total_scrubbed += int(rep.total_scrubbed)
        secrets_scrubbed += int(rep.secrets_scrubbed)
        paths_scrubbed += int(rep.paths_scrubbed)
        for key, val in rep.categories.items():
            categories[key] = categories.get(key, 0) + int(val)
    return ScrubReport(
        total_scrubbed=total_scrubbed,
        secrets_scrubbed=secrets_scrubbed,
        paths_scrubbed=paths_scrubbed,
        categories=categories,
        leaks_remaining=int(leaks_remaining),
        clean=(int(leaks_remaining) == 0),
    )


def scrub_trajectory_steps(
    steps: Sequence[str | Mapping[str, Any]],
    *,
    repo_root: Path | str | None = None,
) -> tuple[tuple[str, ...], ScrubReport]:
    """Extract command strings from ``steps``, scrub each step, and verify zero leaks."""
    scrubbed_steps: list[str] = []
    reports: list[ScrubReport] = []
    for step in steps:
        raw = _extract_step_command(step)
        if not raw.strip():
            continue
        cleaned, rep = scrub_trajectory_text(raw, repo_root=repo_root)
        scrubbed_steps.append(cleaned)
        reports.append(rep)
    leaks = sum(verify_zero_leaks(s) for s in scrubbed_steps)
    return tuple(scrubbed_steps), _merge_scrub_reports(reports, leaks_remaining=leaks)


def normalize_trajectory_steps(
    steps: Sequence[str | Mapping[str, Any]],
    *,
    repo_root: Path | str | None = None,
) -> tuple[tuple[str, ...], ScrubReport]:
    """Normalize whitespace in trajectory steps and delegate to ``scrub_trajectory_steps``."""
    normalized: list[str] = []
    for step in steps:
        raw = _extract_step_command(step)
        collapsed = " ".join(raw.split())
        if collapsed:
            normalized.append(collapsed)
    return scrub_trajectory_steps(normalized, repo_root=repo_root)


def compute_trajectory_sha256(steps: Sequence[str]) -> str:
    """Return deterministic SHA-256 hex digest of normalized trajectory ``steps``."""
    payload = json.dumps(list(steps), separators=(",", ":"), ensure_ascii=True)
    return _sha256_text(payload)


@dataclass
class LiveTrajectory:
    """Verified multi-step live trajectory candidate for crystallization."""

    trajectory_id: str
    session_id: str
    steps: tuple[str, ...]
    verified: bool = True
    exit_codes: tuple[int, ...] = ()


@dataclass
class CrystallizationReceipt:
    """Per-trajectory crystallization receipt emitted by ``crystallize_live_trajectories``."""

    skill_id: str
    trajectory_sha256: str
    pack_sha256: str
    script_sha256: str
    version: int
    status: str
    occurrences: int
    distinct_sessions: int
    cost_usd: float = 0.0
    compiler_abi: str = "smartscripts.v2"
    manifest_path: str = ""
    script_path: str = ""
    shadow_verify: ShadowVerifyResult | None = None
    shadow_passed: bool = False
    determinism_verified: bool = False
    scrub_report: ScrubReport | None = None
    ledger_recorded: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": str(self.skill_id),
            "trajectory_sha256": str(self.trajectory_sha256),
            "pack_sha256": str(self.pack_sha256),
            "script_sha256": str(self.script_sha256),
            "version": int(self.version),
            "status": str(self.status),
            "occurrences": int(self.occurrences),
            "distinct_sessions": int(self.distinct_sessions),
            "cost_usd": float(self.cost_usd),
            "compiler_abi": str(self.compiler_abi),
            "manifest_path": str(self.manifest_path),
            "script_path": str(self.script_path),
            "shadow_verify": self.shadow_verify.to_dict() if self.shadow_verify else None,
            "shadow_passed": bool(self.shadow_passed),
            "determinism_verified": bool(self.determinism_verified),
            "scrub_report": self.scrub_report.to_dict() if self.scrub_report else None,
            "ledger_recorded": bool(self.ledger_recorded),
            "reason": str(self.reason),
        }


@dataclass
class CrystallizationReport:
    """Aggregate report returned by ``crystallize_live_trajectories``."""

    store_dir: str
    trajectories_analyzed: int
    recurring_candidates: int
    graduated_count: int
    already_graduated_count: int
    rejected_count: int
    receipts: list[CrystallizationReceipt] = field(default_factory=list)
    ledger_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_dir": str(self.store_dir),
            "trajectories_analyzed": int(self.trajectories_analyzed),
            "recurring_candidates": int(self.recurring_candidates),
            "graduated_count": int(self.graduated_count),
            "already_graduated_count": int(self.already_graduated_count),
            "rejected_count": int(self.rejected_count),
            "receipts": [r.to_dict() for r in self.receipts],
            "ledger_path": str(self.ledger_path),
        }


_TRIVIAL_PROBE_FLAGS = frozenset({"--help", "--version", "-V", "-help", "/?", "-?"})
_TRIVIAL_PROBE_TAIL_ONLY = frozenset({"-h", "-v", "help", "version"})
_TRIVIAL_PROBE_COMMANDS = frozenset({"true", ":", "noop"})


def _is_trivial_probe_argv(argv: Sequence[str]) -> bool:
    """Return True when a command argv is only a help/version/no-op probe."""
    if not argv:
        return True
    head = Path(str(argv[0]).strip()).name.lower()
    if head in _TRIVIAL_PROBE_COMMANDS:
        return True
    tail = [str(tok).strip() for tok in argv[1:]]
    if not tail:
        return False
    lower_tail = [tok.lower() for tok in tail]
    if any(tok in _TRIVIAL_PROBE_FLAGS for tok in tail):
        return True
    if lower_tail[-1] in {"-h", "--help", "--version"}:
        return True
    if len(lower_tail) == 1 and lower_tail[0] in _TRIVIAL_PROBE_TAIL_ONLY:
        return True
    return len(tail) >= 1 and tail[0] == "-c" and (len(tail) == 1 or tail[1] in {"", "pass"})


def crystallize_live_trajectories(
    trajectories: Sequence[LiveTrajectory | Mapping[str, Any]],
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    min_occurrences: int = 2,
    min_steps: int = 2,
    shadow_cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
    shadow_verifier: Any = None,
    post_swap_check: Callable[[Path], bool | tuple[bool, str]] | None = None,
    cutover_receipts_path: Path | str | None = None,
) -> CrystallizationReport:
    """Autonomously crystallize recurring verified trajectories into ``smartscripts.v2`` skills."""
    if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0.0:
        raise ValueError(f"timeout_sec must be a finite positive number, got {timeout_sec!r}")
    store_root = Path(store_dir)
    store_root.mkdir(parents=True, exist_ok=True)
    repo_p = Path(repo_root)
    verify_cwd = Path(shadow_cwd) if shadow_cwd is not None else repo_p
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else repo_p / ".ops" / "capability_ledger.jsonl"
    )
    cutover_log = (
        Path(cutover_receipts_path)
        if cutover_receipts_path is not None
        else store_root / "cutover_receipts.jsonl"
    )
    req_occurrences = max(1, int(min_occurrences))
    req_steps = max(1, int(min_steps))

    grouped: dict[str, dict[str, Any]] = {}
    trajectories_analyzed = 0

    for item in trajectories:
        trajectories_analyzed += 1
        if isinstance(item, Mapping):
            verified = item.get("verified") is True
            raw_steps = item.get("steps") or ()
            raw_exit_codes = item.get("exit_codes")
            session_id = str(item.get("session_id") or "")
        elif isinstance(item, LiveTrajectory):
            verified = item.verified is True
            raw_steps = item.steps
            raw_exit_codes = item.exit_codes
            session_id = str(item.session_id)
        else:
            continue

        if not verified:
            continue
        if not isinstance(raw_steps, (list, tuple)):
            continue
        if not raw_steps or not isinstance(raw_exit_codes, (list, tuple)):
            continue
        exit_codes_list: list[int] = []
        bad_exit_code = False
        for c in raw_exit_codes:
            if isinstance(c, bool) or not isinstance(c, int):
                bad_exit_code = True
                break
            exit_codes_list.append(c)
        if bad_exit_code:
            continue
        exit_codes = tuple(exit_codes_list)
        if not exit_codes or len(exit_codes) != len(raw_steps) or any(c != 0 for c in exit_codes):
            continue

        norm_steps, scrub_rep = normalize_trajectory_steps(raw_steps, repo_root=repo_p)
        if len(norm_steps) < req_steps:
            continue

        traj_sha = compute_trajectory_sha256(norm_steps)
        entry = grouped.get(traj_sha)
        if entry is None:
            grouped[traj_sha] = {
                "steps": norm_steps,
                "occurrences": 1,
                "sessions": {session_id} if session_id else set(),
                "scrub_reports": [scrub_rep],
            }
        else:
            entry["occurrences"] += 1
            if session_id:
                entry["sessions"].add(session_id)
            entry["scrub_reports"].append(scrub_rep)

    candidates = [
        (traj_sha, entry)
        for traj_sha, entry in grouped.items()
        if entry["occurrences"] >= req_occurrences
    ]

    receipts: list[CrystallizationReceipt] = []
    graduated_count = 0
    already_graduated_count = 0
    rejected_count = 0

    for traj_sha, entry in candidates:
        skill_id = f"cryst-{traj_sha[:12]}"
        steps: tuple[str, ...] = entry["steps"]
        occurrences: int = int(entry["occurrences"])
        distinct_sessions: int = len(entry["sessions"])
        step_leaks = sum(verify_zero_leaks(s) for s in steps)
        scrub_report = _merge_scrub_reports(entry["scrub_reports"], leaks_remaining=step_leaks)

        already, active_ver, active_sha, m_path, s_path = _check_already_graduated(
            store_root, skill_id, traj_sha
        )
        if already:
            existing_manifest = _safe_read_json(m_path) or {}
            pack_sha = str(existing_manifest.get("pack_sha256") or "")
            if not pack_sha:
                pack_sha = _sha256_text(
                    json.dumps(
                        {
                            "manifest_sha256": str(existing_manifest.get("manifest_sha256") or ""),
                            "script_sha256": active_sha,
                            "trajectory_sha256": traj_sha,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
            already_graduated_count += 1
            receipts.append(
                CrystallizationReceipt(
                    skill_id=skill_id,
                    trajectory_sha256=traj_sha,
                    pack_sha256=pack_sha,
                    script_sha256=active_sha,
                    version=active_ver,
                    status="already_graduated",
                    occurrences=occurrences,
                    distinct_sessions=distinct_sessions,
                    cost_usd=0.0,
                    compiler_abi="smartscripts.v2",
                    manifest_path=str(m_path),
                    script_path=str(s_path),
                    shadow_passed=True,
                    determinism_verified=True,
                    scrub_report=scrub_report,
                    ledger_recorded=False,
                    reason="matching healthy active version exists",
                )
            )
            continue

        step_argvs = [_split_command_argv(cmd) for cmd in steps]
        if not step_argvs or any(not argv for argv in step_argvs):
            rejected_count += 1
            receipts.append(
                CrystallizationReceipt(
                    skill_id=skill_id,
                    trajectory_sha256=traj_sha,
                    pack_sha256="",
                    script_sha256="",
                    version=0,
                    status="rejected_invalid_steps",
                    occurrences=occurrences,
                    distinct_sessions=distinct_sessions,
                    scrub_report=scrub_report,
                    reason="empty command argv in trajectory",
                )
            )
            continue

        if all(_is_trivial_probe_argv(argv) for argv in step_argvs):
            rejected_count += 1
            receipts.append(
                CrystallizationReceipt(
                    skill_id=skill_id,
                    trajectory_sha256=traj_sha,
                    pack_sha256="",
                    script_sha256="",
                    version=0,
                    status="rejected_trivial_probe",
                    occurrences=occurrences,
                    distinct_sessions=distinct_sessions,
                    shadow_passed=False,
                    determinism_verified=False,
                    scrub_report=scrub_report,
                    ledger_recorded=False,
                    reason="trivial help/version/probe-only trajectory cannot be crystallized",
                )
            )
            continue

        compiled_steps: list[SmartScriptStep] = []
        safety_error = ""
        for idx, argv in enumerate(step_argvs):
            step_obj = SmartScriptStep(
                step_index=idx,
                step_kind="shell",
                modality="cli",
                action=steps[idx],
                params={"argv": argv},
                expected_exit_code=0,
                timeout_s=float(timeout_sec),
            )
            ok, reason = validate_step_safety(step_obj)
            if not ok:
                safety_error = reason
                break
            compiled_steps.append(step_obj)

        if safety_error:
            rejected_count += 1
            receipts.append(
                CrystallizationReceipt(
                    skill_id=skill_id,
                    trajectory_sha256=traj_sha,
                    pack_sha256="",
                    script_sha256="",
                    version=0,
                    status="rejected_unsafe_step",
                    occurrences=occurrences,
                    distinct_sessions=distinct_sessions,
                    scrub_report=scrub_report,
                    reason=f"step safety rejected: {safety_error}",
                )
            )
            continue

        with tempfile.TemporaryDirectory(
            prefix=f".staging-{skill_id}-", dir=str(store_root)
        ) as staging_root_str:
            staging_root = Path(staging_root_str)
            staging_skill_dir = staging_root / skill_id
            staging_skill_dir.mkdir(parents=True, exist_ok=True)

            script_source = _generate_executable_script(
                skill_id=skill_id,
                version=1,
                motif_sha256=traj_sha,
                step_argvs=step_argvs,
            )
            script_sha = _sha256_text(script_source)

            manifest = SmartScriptManifest(
                skill_id=skill_id,
                workflow_name=skill_id,
                version=1,
                schema_version="2.1",
                manifest_schema_version="2.1",
                compiler_abi="smartscripts.v2",
                fractalpus_version_compat=DEFAULT_FRACTALPUS_VERSION_COMPAT,
                steps=compiled_steps,
                source_trajectory_ids=[traj_sha],
                provenance=PROVENANCE_LIVE,
                compiled_at_utc=_utc_now_iso(),
                script_filename="v1.py",
                script_sha256=script_sha,
            )
            manifest.manifest_sha256 = manifest.compute_sha256()

            pack_sha = _sha256_text(
                json.dumps(
                    {
                        "manifest_sha256": manifest.manifest_sha256,
                        "script_sha256": script_sha,
                        "trajectory_sha256": traj_sha,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )

            manifest_dict = manifest.to_dict()
            manifest_dict["motif_sha256"] = traj_sha
            manifest_dict["trajectory_sha256"] = traj_sha
            manifest_dict["pack_sha256"] = pack_sha
            manifest_dict["scrub_report"] = scrub_report.to_dict()
            manifest_text = json.dumps(manifest_dict, indent=2, sort_keys=True) + "\n"

            _atomic_write_text(staging_skill_dir / "v1.py", script_source)
            _atomic_write_text(staging_skill_dir / "v1.manifest.json", manifest_text)
            _atomic_write_text(
                staging_skill_dir / "active.json",
                json.dumps(
                    {
                        "skill_id": skill_id,
                        "active_version": 1,
                        "versions": [1],
                        "history": [
                            {
                                "version": 1,
                                "parent_version": None,
                                "reason": "crystallized",
                                "timestamp_utc": _utc_now_iso(),
                            }
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )

            artifact_leaks = verify_zero_leaks(script_source) + verify_zero_leaks(manifest_text)
            if artifact_leaks > 0:
                rejected_count += 1
                leak_report = ScrubReport(
                    total_scrubbed=scrub_report.total_scrubbed,
                    secrets_scrubbed=scrub_report.secrets_scrubbed,
                    paths_scrubbed=scrub_report.paths_scrubbed,
                    categories=dict(scrub_report.categories),
                    leaks_remaining=artifact_leaks,
                    clean=False,
                )
                receipts.append(
                    CrystallizationReceipt(
                        skill_id=skill_id,
                        trajectory_sha256=traj_sha,
                        pack_sha256=pack_sha,
                        script_sha256=script_sha,
                        version=1,
                        status="rejected_scrub_leak",
                        occurrences=occurrences,
                        distinct_sessions=distinct_sessions,
                        scrub_report=leak_report,
                        reason=f"scrub leak detected in staged artifacts ({artifact_leaks} remaining)",
                    )
                )
                continue

            if shadow_verifier is not None:
                sv1 = shadow_verifier(
                    skill_id=skill_id,
                    store_dir=staging_root,
                    expected_commands=steps,
                    cwd=verify_cwd,
                    timeout_sec=timeout_sec,
                )
                shadow_passed = bool(sv1.passed)
                determinism_verified = shadow_passed
            else:
                sv1 = shadow_verify_skill(
                    skill_id,
                    store_dir=staging_root,
                    expected_commands=steps,
                    cwd=verify_cwd,
                    timeout_sec=timeout_sec,
                )
                sv2 = shadow_verify_skill(
                    skill_id,
                    store_dir=staging_root,
                    expected_commands=steps,
                    cwd=verify_cwd,
                    timeout_sec=timeout_sec,
                )
                shadow_passed = bool(sv1.passed and sv2.passed)
                determinism_verified = bool(
                    shadow_passed and sv1.shadow_exit_codes == sv2.shadow_exit_codes
                )
                if shadow_passed and not determinism_verified:
                    sv1.mismatches.append(
                        f"non-deterministic shadow_exit_codes: run1={sv1.shadow_exit_codes}, "
                        f"run2={sv2.shadow_exit_codes}"
                    )

            if not (shadow_passed and determinism_verified):
                sv1.rolled_back = True
                rejected_count += 1
                receipts.append(
                    CrystallizationReceipt(
                        skill_id=skill_id,
                        trajectory_sha256=traj_sha,
                        pack_sha256=pack_sha,
                        script_sha256=script_sha,
                        version=1,
                        status="rejected_shadow_verify",
                        occurrences=occurrences,
                        distinct_sessions=distinct_sessions,
                        shadow_verify=sv1,
                        shadow_passed=shadow_passed,
                        determinism_verified=determinism_verified,
                        scrub_report=scrub_report,
                        reason="; ".join(sv1.mismatches)
                        or sv1.error
                        or "shadow verification failed",
                    )
                )
                continue

            target_skill_dir = store_root / skill_id
            cutover = execute_atomic_cutover(
                skill_id,
                staging_dir=staging_skill_dir,
                target_dir=target_skill_dir,
                receipt_path=cutover_log,
                post_swap_check=post_swap_check,
                metadata={
                    "pipeline": "crystallize_live_trajectories",
                    "trajectory_sha256": traj_sha,
                    "pack_sha256": pack_sha,
                    "script_sha256": script_sha,
                    "version": 1,
                },
            )
            if cutover.rolled_back:
                sv1.rolled_back = True
                rejected_count += 1
                receipts.append(
                    CrystallizationReceipt(
                        skill_id=skill_id,
                        trajectory_sha256=traj_sha,
                        pack_sha256=pack_sha,
                        script_sha256=script_sha,
                        version=1,
                        status="rolled_back",
                        occurrences=occurrences,
                        distinct_sessions=distinct_sessions,
                        shadow_verify=sv1,
                        shadow_passed=False,
                        determinism_verified=determinism_verified,
                        scrub_report=scrub_report,
                        reason=cutover.reason,
                    )
                )
                continue

            _atomic_write_text(
                target_skill_dir / "health.json",
                json.dumps(
                    {
                        "skill_id": skill_id,
                        "version": 1,
                        "state": "healthy",
                        "consecutive_failures": 0,
                        "updated_at_utc": _utc_now_iso(),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )

        try:
            from fractalpus.smartscripts.runtime import update_capability_index

            update_capability_index(store_root)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("update_capability_index failed for %s: %s", store_root, exc)

        ledger_recorded = False
        try:
            # Do NOT emit premature live "verified"/"effective" credit before a live invocation.
            seed_res = record_seed_lifecycle_events(
                repo_p,
                [
                    {
                        "skill_id": skill_id,
                        "version": 1,
                        "source": "crystallize_live_trajectories",
                        "enabled": True,
                        "degraded": False,
                        "health_state": "healthy",
                        "motif_sha256": traj_sha,
                        "trajectory_sha256": traj_sha,
                        "pack_sha256": pack_sha,
                        "script_sha256": script_sha,
                        "occurrences": occurrences,
                        "shadow_verified": True,
                    }
                ],
                store_dir=store_root,
                ledger_path=target_ledger,
            )
            ledger_recorded = int(seed_res.get("emitted", 0)) >= 0
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("ledger recording failed for %s: %s", skill_id, exc)
            ledger_recorded = False

        graduated_count += 1
        receipts.append(
            CrystallizationReceipt(
                skill_id=skill_id,
                trajectory_sha256=traj_sha,
                pack_sha256=pack_sha,
                script_sha256=script_sha,
                version=1,
                status="graduated",
                occurrences=occurrences,
                distinct_sessions=distinct_sessions,
                cost_usd=0.0,
                compiler_abi="smartscripts.v2",
                manifest_path=str(target_skill_dir / "v1.manifest.json"),
                script_path=str(target_skill_dir / "v1.py"),
                shadow_verify=sv1,
                shadow_passed=True,
                determinism_verified=True,
                scrub_report=scrub_report,
                ledger_recorded=ledger_recorded,
                reason="crystallized, shadow verified, and promoted",
            )
        )

    return CrystallizationReport(
        store_dir=str(store_root),
        trajectories_analyzed=trajectories_analyzed,
        recurring_candidates=len(candidates),
        graduated_count=graduated_count,
        already_graduated_count=already_graduated_count,
        rejected_count=rejected_count,
        receipts=receipts,
        ledger_path=str(target_ledger),
    )
