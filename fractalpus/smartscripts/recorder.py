"""SmartScripts live trajectory recorder and WAL persistence.

Pure Python 3.10+ stdlib implementation providing:
- Cross-platform atomic single-line JSONL append (``msvcrt.locking`` on Windows,
  ``fcntl.flock`` on POSIX).
- ``RecordedStep`` and ``RecordedTrajectory`` dataclasses compatible with
  ``fractalpus.skill_compiler`` (``VerificationReceipt``, ``TrajectoryStep``,
  ``WorkflowTrajectory``).
- ``TrajectoryRecorder`` context manager for recording shell commands, Python
  callables, CUL actions, and deterministic assertions.
- Multi-step CLI session helpers (``start_session``, ``append_session_step``,
  ``finish_session``) backed by JSON session state files.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
)

__all__ = [
    "VALID_STEP_KINDS",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "VALID_PROVENANCES",
    "CAPABILITY_LEDGER_STATES",
    "atomic_append_jsonl",
    "emit_capability_ledger_event",
    "is_trajectory_capture_enabled",
    "load_wal",
    "RecordedStep",
    "RecordedTrajectory",
    "TrajectoryRecorder",
    "start_session",
    "append_session_step",
    "finish_session",
]

VALID_STEP_KINDS: frozenset[str] = frozenset(
    {"shell", "python_callable", "cul_action", "assertion"}
)
PROVENANCE_LIVE: str = "live_execution"
PROVENANCE_SYNTHETIC: str = "synthetic_test"
VALID_PROVENANCES: frozenset[str] = frozenset({PROVENANCE_LIVE, PROVENANCE_SYNTHETIC})
CAPABILITY_LEDGER_STATES: frozenset[str] = frozenset(
    {
        "available",
        "enabled",
        "discovered",
        "selected",
        "invoked",
        "executed",
        "effective",
        "verified",
    }
)

_LOCK_MAX_RETRIES = 50
_LOCK_RETRY_SLEEP_S = 0.02

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET)\s*=\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(password\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)


def _redact_text(text: str) -> str:
    if not text:
        return text
    result = text
    for pat, repl in _SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        redacted: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                redacted[k] = "REDACTED"
            else:
                redacted[k] = _redact_obj(v)
        return redacted
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj(item) for item in obj)
    return obj


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso_utc(ts: str) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _compute_receipt_hash(
    trajectory_id: str,
    workflow_name: str,
    steps: Sequence[RecordedStep],
    verification_core: dict[str, Any],
) -> str:
    digest_payload = {
        "trajectory_id": trajectory_id,
        "workflow_name": workflow_name,
        "steps": [
            {
                "step_index": s.step_index,
                "step_kind": s.step_kind,
                "action": s.action,
                "exit_code": s.exit_code,
                "stdout_sha256": s.stdout_sha256,
                "succeeded": s.succeeded,
            }
            for s in steps
        ],
        "verification": verification_core,
    }
    return _sha256_text(_canonical_json(digest_payload))


def atomic_append_jsonl(path: Path | str, payload: dict[str, Any]) -> None:
    """Atomically append a single JSONL record to ``path``.

    Uses ``msvcrt.locking`` with bounded retry on Windows and ``fcntl.flock``
    on POSIX. Creates parent directories if they do not exist.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")

    with open(target, "a+b") as fh:
        if os.name == "nt":
            import msvcrt

            locked = False
            last_err: OSError | None = None
            for _ in range(_LOCK_MAX_RETRIES):
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    last_err = exc
                    time.sleep(_LOCK_RETRY_SLEEP_S)
            if not locked:
                raise OSError(
                    f"Failed to acquire Windows file lock on {target} "
                    f"after {_LOCK_MAX_RETRIES} retries"
                ) from last_err
            try:
                fh.seek(0, os.SEEK_END)
                fh.write(line_bytes)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.seek(0, os.SEEK_END)
                fh.write(line_bytes)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def emit_capability_ledger_event(
    ledger_path: Path | str,
    *,
    capability_id: str,
    state: str,
    kind: str = "smartscript",
    detail: dict[str, Any] | None = None,
    event_id: str | None = None,
    execution_id: str | None = None,
    parent_event_id: str | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Validate and atomically append a capability ledger event to ``ledger_path``."""
    if state not in CAPABILITY_LEDGER_STATES:
        raise ValueError(
            f"Invalid capability ledger state {state!r}; "
            f"expected one of {sorted(CAPABILITY_LEDGER_STATES)}"
        )
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; "
            f"expected one of {sorted(VALID_PROVENANCES)}"
        )
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "event_id": str(event_id) if event_id is not None else uuid.uuid4().hex,
        "execution_id": str(execution_id) if execution_id is not None else "",
        "parent_event_id": str(parent_event_id) if parent_event_id is not None else None,
        "capability_id": str(capability_id),
        "kind": str(kind),
        "state": str(state),
        "provenance": str(provenance),
        "detail": copy.deepcopy(detail) if detail is not None else {},
    }
    atomic_append_jsonl(ledger_path, record)
    return record


def is_trajectory_capture_enabled(
    repo_root: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if local trajectory capture is enabled (default True out-of-the-box).

    Can be explicitly disabled via ``FRACTALPUS_CAPTURE_TRAJECTORIES=0`` or
    ``smartscripts.capture_trajectories: false`` in ``.ops/fractalpus.json``.
    """
    env_map = os.environ if env is None else env
    raw_env = str(env_map.get("FRACTALPUS_CAPTURE_TRAJECTORIES", "")).strip().lower()
    if raw_env in {"1", "true", "yes"}:
        return True
    if raw_env in {"0", "false", "no"}:
        return False

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    cfg_path = root / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return True
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    smartscripts_cfg = data.get("smartscripts")
    if not isinstance(smartscripts_cfg, dict):
        return True
    explicit = smartscripts_cfg.get("capture_trajectories")
    if isinstance(explicit, bool):
        return explicit
    return True


@dataclass
class RecordedStep:
    step_index: int
    step_kind: str
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 0
    expected_exit_code: int = 0
    started_at_utc: str = ""
    ended_at_utc: str = ""
    latency_ms: float = 0.0
    stdout: str = ""
    stderr: str = ""
    stdout_sha256: str = ""
    outputs: dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    succeeded: bool = True
    attempt: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "step_kind": str(self.step_kind),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "exit_code": int(self.exit_code),
            "expected_exit_code": int(self.expected_exit_code),
            "started_at_utc": str(self.started_at_utc),
            "ended_at_utc": str(self.ended_at_utc),
            "latency_ms": float(self.latency_ms),
            "stdout": str(self.stdout),
            "stderr": str(self.stderr),
            "stdout_sha256": str(self.stdout_sha256),
            "outputs": copy.deepcopy(self.outputs),
            "tokens_used": int(self.tokens_used),
            "succeeded": bool(self.succeeded),
            "attempt": int(self.attempt),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedStep:
        if not isinstance(data, dict):
            raise ValueError("RecordedStep must be a dict")
        return cls(
            step_index=int(data["step_index"]),
            step_kind=str(data["step_kind"]),
            modality=str(data["modality"]),
            action=str(data["action"]),
            params=copy.deepcopy(data.get("params") or {}),
            exit_code=int(data.get("exit_code", 0)),
            expected_exit_code=int(data.get("expected_exit_code", 0)),
            started_at_utc=str(data.get("started_at_utc", "")),
            ended_at_utc=str(data.get("ended_at_utc", "")),
            latency_ms=float(data.get("latency_ms", 0.0)),
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            stdout_sha256=str(data.get("stdout_sha256", "")),
            outputs=copy.deepcopy(data.get("outputs") or {}),
            tokens_used=int(data.get("tokens_used", 0)),
            succeeded=bool(data.get("succeeded", True)),
            attempt=int(data.get("attempt", 1)),
        )


@dataclass
class RecordedTrajectory:
    trajectory_id: str
    workflow_name: str
    inputs: dict[str, Any]
    steps: list[RecordedStep]
    outputs: dict[str, Any]
    verification: VerificationReceipt
    provenance: str = PROVENANCE_LIVE
    source_tier: str = "system2_llm"
    started_at_utc: str = ""
    ended_at_utc: str = ""
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "inputs": copy.deepcopy(self.inputs),
            "steps": [s.to_dict() for s in self.steps],
            "outputs": copy.deepcopy(self.outputs),
            "verification": self.verification.to_dict(),
            "provenance": str(self.provenance),
            "source_tier": str(self.source_tier),
            "started_at_utc": str(self.started_at_utc),
            "ended_at_utc": str(self.ended_at_utc),
            "total_latency_ms": float(self.total_latency_ms),
            "total_tokens": int(self.total_tokens),
            "timestamp_utc": str(self.timestamp_utc),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedTrajectory:
        if not isinstance(data, dict):
            raise ValueError("RecordedTrajectory must be a dict")
        return cls(
            trajectory_id=str(data["trajectory_id"]),
            workflow_name=str(data["workflow_name"]),
            inputs=copy.deepcopy(data.get("inputs") or {}),
            steps=[RecordedStep.from_dict(s) for s in data.get("steps") or []],
            outputs=copy.deepcopy(data.get("outputs") or {}),
            verification=VerificationReceipt.from_dict(data["verification"]),
            provenance=str(data.get("provenance", "")),
            source_tier=str(data.get("source_tier", "system2_llm")),
            started_at_utc=str(data.get("started_at_utc", "")),
            ended_at_utc=str(data.get("ended_at_utc", "")),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            total_tokens=int(data.get("total_tokens", 0)),
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )

    def to_workflow_trajectory(self) -> WorkflowTrajectory:
        wf_steps = [
            TrajectoryStep(
                step_index=s.step_index,
                modality=s.modality,
                action=s.action,
                params=copy.deepcopy(s.params),
                expected_exit_code=s.expected_exit_code,
                latency_ms=s.latency_ms,
                tokens_used=s.tokens_used,
            )
            for s in self.steps
        ]
        return WorkflowTrajectory(
            trajectory_id=self.trajectory_id,
            workflow_name=self.workflow_name,
            inputs=copy.deepcopy(self.inputs),
            steps=wf_steps,
            outputs=copy.deepcopy(self.outputs),
            verification=VerificationReceipt.from_dict(self.verification.to_dict()),
            source_tier=self.source_tier,
            total_latency_ms=self.total_latency_ms,
            total_tokens=self.total_tokens,
            timestamp_utc=self.timestamp_utc or self.ended_at_utc,
            provenance=self.provenance,
        )


def load_wal(wal_path: Path | str) -> list[RecordedTrajectory]:
    """Load all ``RecordedTrajectory`` entries from a JSONL WAL file."""
    path = Path(wal_path)
    if not path.exists():
        return []
    trajectories: list[RecordedTrajectory] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            trajectories.append(RecordedTrajectory.from_dict(json.loads(stripped)))
    return trajectories


class TrajectoryRecorder:
    """Context manager for recording live execution trajectories to a WAL."""

    def __init__(
        self,
        workflow_name: str,
        wal_path: Path | str = ".ops/smartscripts/trajectories.wal.jsonl",
        inputs: dict[str, Any] | None = None,
        provenance: str = PROVENANCE_LIVE,
        source_tier: str = "system2_llm",
        trajectory_id: str | None = None,
    ) -> None:
        if provenance not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
            )
        self.workflow_name = str(workflow_name)
        self.wal_path = Path(wal_path)
        self.inputs: dict[str, Any] = copy.deepcopy(inputs) if inputs is not None else {}
        self.provenance = provenance
        self.source_tier = str(source_tier)
        self.trajectory_id = trajectory_id or f"traj-{uuid.uuid4().hex[:12]}"
        self.steps: list[RecordedStep] = []
        self.started_at_utc: str = _utc_now_iso()
        self._start_perf: float = time.perf_counter()
        self._finished: bool = False
        self._trajectory: RecordedTrajectory | None = None

    def __enter__(self) -> TrajectoryRecorder:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self._finished:
            verified = False if exc_type is not None else None
            self.finish(verified=verified)

    def _next_step_index(self) -> int:
        return len(self.steps)

    def run_shell(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float = 60.0,
        expected_exit_code: int = 0,
        tokens_used: int = 0,
        output_parser: Callable[[str], dict[str, Any]] | None = None,
        action: str | None = None,
    ) -> RecordedStep:
        argv_list = [str(a) for a in argv]
        if not argv_list:
            raise ValueError("run_shell requires a non-empty argv sequence")
        started_utc = _utc_now_iso()
        t0 = time.perf_counter()
        stdout = ""
        stderr = ""
        exit_code = -1
        parsed_outputs: dict[str, Any] = {}
        try:
            proc = subprocess.run(
                argv_list,
                shell=False,
                capture_output=True,
                text=True,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                timeout=timeout_s,
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            exit_code = int(proc.returncode)
        except subprocess.TimeoutExpired as exc:
            stdout = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            if stderr:
                stderr = f"{stderr}\nTimeoutExpired after {timeout_s}s"
            else:
                stderr = f"TimeoutExpired after {timeout_s}s"
            exit_code = -1
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ended_utc = _utc_now_iso()
        succeeded = exit_code == expected_exit_code
        if output_parser is not None:
            try:
                parsed = output_parser(stdout)
                if isinstance(parsed, dict):
                    parsed_outputs = parsed
            except Exception as parse_exc:
                parsed_outputs = {"parse_error": str(parse_exc)}
                succeeded = False

        params: dict[str, Any] = {"argv": argv_list, "timeout_s": float(timeout_s)}
        if cwd is not None:
            params["cwd"] = str(cwd)

        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="shell",
            modality="cli",
            action=action or argv_list[0],
            params=params,
            exit_code=exit_code,
            expected_exit_code=int(expected_exit_code),
            started_at_utc=started_utc,
            ended_at_utc=ended_utc,
            latency_ms=latency_ms,
            stdout=stdout,
            stderr=stderr,
            stdout_sha256=_sha256_text(stdout),
            outputs=parsed_outputs,
            tokens_used=int(tokens_used),
            succeeded=succeeded,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def run_callable(
        self,
        fn: Callable[..., Any],
        *args: Any,
        callable_name: str | None = None,
        tokens_used: int = 0,
        **kwargs: Any,
    ) -> RecordedStep:
        name = callable_name or getattr(fn, "__name__", fn.__class__.__name__)
        started_utc = _utc_now_iso()
        t0 = time.perf_counter()
        stdout = ""
        stderr = ""
        exit_code = 0
        outputs: dict[str, Any] = {}
        succeeded = True
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                outputs = copy.deepcopy(result)
            elif result is not None:
                outputs = {"result": result}
            stdout = json.dumps(outputs, sort_keys=True, default=str)
        except Exception as exc:
            exit_code = 1
            stderr = f"{type(exc).__name__}: {exc}"
            succeeded = False
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ended_utc = _utc_now_iso()

        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="python_callable",
            modality="python",
            action=name,
            params={"args": list(args), "kwargs": copy.deepcopy(kwargs)},
            exit_code=exit_code,
            expected_exit_code=0,
            started_at_utc=started_utc,
            ended_at_utc=ended_utc,
            latency_ms=latency_ms,
            stdout=stdout,
            stderr=stderr,
            stdout_sha256=_sha256_text(stdout),
            outputs=outputs,
            tokens_used=int(tokens_used),
            succeeded=succeeded,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_cul_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        outputs: dict[str, Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
    ) -> RecordedStep:
        now = _utc_now_iso()
        out = copy.deepcopy(outputs) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="cul_action",
            modality="cul",
            action=str(action),
            params=copy.deepcopy(params),
            exit_code=int(exit_code),
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=int(exit_code) == 0,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_assertion(
        self,
        name: str,
        passed: bool,
        *,
        details: dict[str, Any] | None = None,
    ) -> RecordedStep:
        now = _utc_now_iso()
        ok = bool(passed)
        out = copy.deepcopy(details) if details is not None else {}
        out["passed"] = ok
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="assertion",
            modality="assertion",
            action=str(name),
            params={
                "name": str(name),
                "passed": ok,
                "details": copy.deepcopy(details) if details is not None else {},
            },
            exit_code=0 if ok else 1,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=0.0,
            stdout="",
            stderr="" if ok else f"Assertion failed: {name}",
            stdout_sha256=_sha256_text(""),
            outputs=out,
            tokens_used=0,
            succeeded=ok,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def finish(
        self,
        *,
        verified: bool | None = None,
        outputs: dict[str, Any] | None = None,
        abstained: bool = False,
        total_latency_ms: float | None = None,
    ) -> RecordedTrajectory:
        if self._finished and self._trajectory is not None:
            return self._trajectory

        ended_utc = _utc_now_iso()
        if total_latency_ms is None:
            computed_latency_ms = round((time.perf_counter() - self._start_perf) * 1000.0, 3)
        else:
            computed_latency_ms = round(max(0.0, float(total_latency_ms)), 3)
        total_tokens = sum(int(s.tokens_used) for s in self.steps)

        assertions = [s for s in self.steps if s.step_kind == "assertion"]
        if assertions:
            assertions_total = len(assertions)
            assertions_passed = sum(1 for a in assertions if a.succeeded)
        else:
            assertions_total = len(self.steps)
            assertions_passed = sum(1 for s in self.steps if s.succeeded)

        all_succeeded = all(s.succeeded for s in self.steps) if self.steps else False
        overall_exit_code = 0 if all_succeeded else 1
        if verified is None:
            is_verified = (
                bool(all_succeeded)
                and not abstained
                and assertions_total > 0
                and assertions_passed == assertions_total
            )
        else:
            is_verified = bool(verified)

        verification_core = {
            "verified": is_verified,
            "exit_code": overall_exit_code,
            "assertions_passed": assertions_passed,
            "assertions_total": assertions_total,
            "abstained": bool(abstained),
        }
        receipt_hash = _compute_receipt_hash(
            self.trajectory_id, self.workflow_name, self.steps, verification_core
        )
        receipt = VerificationReceipt(
            verified=is_verified,
            exit_code=overall_exit_code,
            assertions_passed=assertions_passed,
            assertions_total=assertions_total,
            abstained=bool(abstained),
            receipt_hash=receipt_hash,
        )

        merged_outputs: dict[str, Any] = {}
        if outputs is not None:
            merged_outputs = copy.deepcopy(outputs)
        elif self.steps:
            for s in self.steps:
                if s.outputs:
                    merged_outputs.update(copy.deepcopy(s.outputs))

        trajectory = RecordedTrajectory(
            trajectory_id=self.trajectory_id,
            workflow_name=self.workflow_name,
            inputs=copy.deepcopy(self.inputs),
            steps=list(self.steps),
            outputs=merged_outputs,
            verification=receipt,
            provenance=self.provenance,
            source_tier=self.source_tier,
            started_at_utc=self.started_at_utc,
            ended_at_utc=ended_utc,
            total_latency_ms=computed_latency_ms,
            total_tokens=total_tokens,
            timestamp_utc=ended_utc,
        )

        atomic_append_jsonl(self.wal_path, _redact_obj(trajectory.to_dict()))
        self._finished = True
        self._trajectory = trajectory
        return trajectory


def _session_file_path(session_dir: Path | str, session_id: str) -> Path:
    return Path(session_dir) / f"{session_id}.session.json"


def _load_session_data(session_dir: Path | str, session_id: str) -> dict[str, Any]:
    path = _session_file_path(session_dir, session_id)
    if not path.exists():
        raise FileNotFoundError(f"Recording session not found: {path}")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _save_session_data(
    session_dir: Path | str, session_id: str, data: dict[str, Any]
) -> Path:
    path = _session_file_path(session_dir, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    redacted = _redact_obj(data)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(redacted, fh, indent=2, sort_keys=True, default=str)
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


def start_session(
    workflow_name: str,
    *,
    session_dir: Path | str,
    wal_path: Path | str,
    inputs: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Start a multi-step CLI recording session persisted to ``session_dir``."""
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )
    session_id = f"sess-{uuid.uuid4().hex[:12]}"
    data: dict[str, Any] = {
        "session_id": session_id,
        "trajectory_id": f"traj-{uuid.uuid4().hex[:12]}",
        "workflow_name": str(workflow_name),
        "wal_path": str(wal_path),
        "inputs": copy.deepcopy(inputs) if inputs is not None else {},
        "provenance": provenance,
        "source_tier": "system2_llm",
        "started_at_utc": _utc_now_iso(),
        "steps": [],
    }
    _save_session_data(session_dir, session_id, data)
    return data


def append_session_step(
    session_id: str,
    *,
    session_dir: Path | str,
    argv: Sequence[str],
    cwd: Path | str | None = None,
    timeout_s: float = 60.0,
    expected_exit_code: int = 0,
    tokens_used: int = 0,
) -> RecordedStep:
    """Execute a shell step and append it to an active recording session."""
    data = _load_session_data(session_dir, session_id)
    recorder = TrajectoryRecorder(
        workflow_name=data["workflow_name"],
        wal_path=data["wal_path"],
        inputs=data.get("inputs"),
        provenance=data.get("provenance", PROVENANCE_LIVE),
        source_tier=data.get("source_tier", "system2_llm"),
        trajectory_id=data.get("trajectory_id"),
    )
    recorder.steps = [RecordedStep.from_dict(s) for s in data.get("steps") or []]
    step = recorder.run_shell(
        argv,
        cwd=cwd,
        timeout_s=timeout_s,
        expected_exit_code=expected_exit_code,
        tokens_used=tokens_used,
    )
    data["steps"] = [s.to_dict() for s in recorder.steps]
    _save_session_data(session_dir, session_id, data)
    return step


def finish_session(
    session_id: str,
    *,
    session_dir: Path | str,
    verified: bool | None = None,
) -> RecordedTrajectory:
    """Finalize a multi-step recording session and append it to the WAL."""
    data = _load_session_data(session_dir, session_id)
    recorder = TrajectoryRecorder(
        workflow_name=data["workflow_name"],
        wal_path=data["wal_path"],
        inputs=data.get("inputs"),
        provenance=data.get("provenance", PROVENANCE_LIVE),
        source_tier=data.get("source_tier", "system2_llm"),
        trajectory_id=data.get("trajectory_id"),
    )
    recorder.started_at_utc = data.get("started_at_utc", recorder.started_at_utc)
    recorder.steps = [RecordedStep.from_dict(s) for s in data.get("steps") or []]
    step_sum_ms = sum(max(0.0, float(s.latency_ms)) for s in recorder.steps)
    wall_ms = 0.0
    started_dt = _parse_iso_utc(str(recorder.started_at_utc or ""))
    ended_dt = _parse_iso_utc(_utc_now_iso())
    if started_dt is not None and ended_dt is not None:
        wall_ms = max(0.0, (ended_dt - started_dt).total_seconds() * 1000.0)
    total_latency_ms = round(max(wall_ms, step_sum_ms), 3)
    trajectory = recorder.finish(verified=verified, total_latency_ms=total_latency_ms)
    session_path = _session_file_path(session_dir, session_id)
    try:
        session_path.unlink(missing_ok=True)
    except OSError:
        pass
    return trajectory
