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
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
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
from fractalpus.smartscripts.ledger_bridge import (
    record_execution_outcome,
    record_seed_lifecycle_events,
)
from fractalpus.smartscripts.native_wal_motif_miner import (
    BUCKET_A_SAFE,
    DEFAULT_MAX_LEN,
    DEFAULT_MIN_LEN,
    DEFAULT_MIN_OCCURRENCES,
    MinedMotif,
    load_wal_events,
    mine_wal_motifs,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    emit_capability_ledger_event,
)
from fractalpus.smartscripts.runtime import update_capability_index
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_FRACTALPUS_VERSION_COMPAT",
    "SEMVER_3_1_0",
    "SEMVER_4_0_0",
    "GraduatedSkillReceipt",
    "GraduationPipelineReport",
    "ReplayExecutionReceipt",
    "ShadowVerifyResult",
    "mine_and_graduate",
    "replay_graduated_skill",
    "shadow_verify_skill",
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
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "timeout": max(0.1, float(timeout_sec)),
        "shell": False,
        **windows_silent_subprocess_kwargs(),
    }
    try:
        proc = subprocess.run(list(argv), check=False, **kwargs)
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
    if expected_sha and script_sha != expected_sha:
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
    if expected_sha and actual_sha != expected_sha:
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


def mine_and_graduate(
    wal_path: Path | str,
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    min_len: int = DEFAULT_MIN_LEN,
    max_len: int = DEFAULT_MAX_LEN,
    shadow_cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
) -> GraduationPipelineReport:
    """Mine Bucket-A motifs from ``wal_path``, compile, shadow-verify, and graduate."""
    wal_p = Path(wal_path)
    store_root = Path(store_dir)
    store_root.mkdir(parents=True, exist_ok=True)
    repo_p = Path(repo_root)
    verify_cwd = Path(shadow_cwd) if shadow_cwd is not None else repo_p
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else repo_p / ".ops" / "capability_ledger.jsonl"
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
                timeout_sec=timeout_sec,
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

            # Promote staged skill directory atomically into store_root / skill_id.
            target_skill_dir = store_root / skill_id
            if target_skill_dir.exists():
                shutil.rmtree(target_skill_dir, ignore_errors=True)
            shutil.move(str(staging_skill_dir), str(target_skill_dir))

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
            update_capability_index(store_root)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("update_capability_index failed for %s: %s", store_root, exc)

        # Record ledger lifecycle receipts (fail-open).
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
                    }
                ],
                store_dir=store_root,
                ledger_path=target_ledger,
            )
            emit_capability_ledger_event(
                target_ledger,
                capability_id=skill_id,
                state="verified",
                kind="smartscript",
                detail={
                    "version": 1,
                    "motif_sha256": motif_sha,
                    "script_sha256": script_sha,
                    "occurrences": motif_occurrences,
                },
                provenance=PROVENANCE_LIVE,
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
