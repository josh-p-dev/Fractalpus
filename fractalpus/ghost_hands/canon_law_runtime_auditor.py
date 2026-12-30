"""Canon Law 1 Runtime Process-Tree & Command-Line Anti-Hollowing Auditor.

Enforces Canon Law 1 (Hybrid Read / Hardware Write) at runtime via a fail-closed
audit gate (``ok=False``, ``exit_code == INPUT_PURITY_EXIT_CODE == 3``).

Reuses existing purity primitives via package-qualified ``fractalpus.*`` imports
and adds:
- Cross-platform live OS process snapshots (``snapshot_live_processes``)
- Arbitrary-depth, cycle-safe iterative process-tree auditing (no caps)
- Secret redaction for all captured command snippets
- Comprehensive hard-ban vector detection returning structured violations
- SHA-256 tamper-evident receipt chaining (``CanonLawAuditChain``)
- Live subprocess execution guard (``run_audited_subprocess``)
- Trace bundle / JSONL chain verification (``audit_trace_bundle``)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self

from fractalpus.ghost_hands.input_purity_gate import (
    _BANNED_SHORTCUT_PATTERNS,
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
)
from fractalpus.ghost_hands.purity_auditor import (
    EXTENDED_VALID_HARDWARE_BACKENDS,
    GENESIS_PREV_HASH,
    compute_receipt_chain_hash,
)

# Re-export referenced primitives cleanly for callers inspecting this module.
__all__ = [
    "BANNED_BACKENDS",
    "EXTENDED_VALID_HARDWARE_BACKENDS",
    "GENESIS_PREV_HASH",
    "INPUT_PURITY_EXIT_CODE",
    "VALID_HARDWARE_ACTIONS",
    "VALID_HARDWARE_BACKENDS",
    "CanonLawAuditChain",
    "CanonLawAuditReceipt",
    "CanonLawExecutionGuard",
    "CanonLawViolation",
    "CanonLawViolationError",
    "ProcessNode",
    "audit_action_envelope",
    "audit_command_line",
    "audit_process_tree",
    "audit_trace_bundle",
    "compute_canon_receipt_hash",
    "redact_secrets",
    "run_audited_subprocess",
    "snapshot_live_processes",
    "verify_receipt_chain",
]

# Extended Canon Law 1 shortcut patterns beyond input_purity_gate._BANNED_SHORTCUT_PATTERNS.
_RUNTIME_EXTRA_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_HTTP_API", re.compile(r"\bhttpx\b", re.IGNORECASE), "httpx"),
    ("SHORTCUT_HTTP_API", re.compile(r"\bInvoke-WebRequest\b", re.IGNORECASE), "Invoke-WebRequest"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessageW\b", re.IGNORECASE), "SendMessageW"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessageW\b", re.IGNORECASE), "PostMessageW"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"osc://", re.IGNORECASE), "osc://"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
)

_ALL_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    *_BANNED_SHORTCUT_PATTERNS,
    *_RUNTIME_EXTRA_PATTERNS,
)

# Secret redaction regexes applied to every captured command snippet.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"',;]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(--(?:token|api[-_]?key|password|secret)(?:=|\s+))(?:\"[^\"]*\"|'[^']*'|[^\s]+)"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b((?:[A-Z0-9_]*_)?(?:API_KEY|KEY|TOKEN|SECRET|PASSWORD)\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s;,]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED_SK]",
    ),
)

_SNIPPET_DISPLAY_WINDOW = 240


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_secrets(text: str) -> str:
    """Redact credentials, tokens, API keys, passwords, and bearer headers from ``text``."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _make_redacted_snippet(text: str, match: re.Match[str] | None = None) -> str:
    if match is None:
        return redact_secrets(text)[:_SNIPPET_DISPLAY_WINDOW]
    start = max(0, match.start() - 60)
    end = min(len(text), match.end() + 60)
    return redact_secrets(text[start:end])


def _format_command(command: str | Sequence[str]) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, Sequence):
        return " ".join(str(part) for part in command)
    return str(command)


def _iter_strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(value)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            yield from _iter_strings(item)


@dataclass(frozen=True)
class ProcessNode:
    """Snapshot record for a single OS process."""

    pid: int
    ppid: int
    name: str
    cmdline: str


@dataclass(frozen=True)
class CanonLawViolation:
    """Immutable record describing a single Canon Law 1 violation."""

    code: str
    vector: str
    detail: str
    redacted_snippet: str
    pid: int | None = None
    parent_pid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "vector": self.vector,
            "detail": self.detail,
            "redacted_snippet": self.redacted_snippet,
            "pid": self.pid,
            "parent_pid": self.parent_pid,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanonLawViolation:
        pid_raw = data.get("pid")
        ppid_raw = data.get("parent_pid")
        return cls(
            code=str(data.get("code", "")),
            vector=str(data.get("vector", "")),
            detail=str(data.get("detail", "")),
            redacted_snippet=redact_secrets(str(data.get("redacted_snippet", ""))),
            pid=int(pid_raw) if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None,
            parent_pid=int(ppid_raw) if isinstance(ppid_raw, int) and not isinstance(ppid_raw, bool) else None,
        )


@dataclass(frozen=True)
class CanonLawAuditReceipt:
    """Immutable, hash-chained audit receipt emitted by Canon Law 1 runtime gates."""

    ok: bool
    exit_code: int
    mode: str
    processes_audited: int
    envelopes_audited: int
    violations: tuple[CanonLawViolation, ...]
    verification_level: str
    timestamp_utc: str
    prev_hash: str
    chain_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "mode": self.mode,
            "processes_audited": self.processes_audited,
            "envelopes_audited": self.envelopes_audited,
            "violations": [v.to_dict() for v in self.violations],
            "verification_level": self.verification_level,
            "timestamp_utc": self.timestamp_utc,
            "prev_hash": self.prev_hash,
            "chain_hash": self.chain_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanonLawAuditReceipt:
        raw_violations = data.get("violations", ())
        violations: list[CanonLawViolation] = []
        if isinstance(raw_violations, Sequence) and not isinstance(raw_violations, (str, bytes)):
            for item in raw_violations:
                if isinstance(item, CanonLawViolation):
                    violations.append(item)
                elif isinstance(item, Mapping):
                    violations.append(CanonLawViolation.from_dict(item))
        return cls(
            ok=bool(data.get("ok", False)),
            exit_code=int(data.get("exit_code", INPUT_PURITY_EXIT_CODE)),
            mode=str(data.get("mode", "")),
            processes_audited=int(data.get("processes_audited", 0)),
            envelopes_audited=int(data.get("envelopes_audited", 0)),
            violations=tuple(violations),
            verification_level=str(data.get("verification_level", "unit_verified")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            prev_hash=str(data.get("prev_hash", "")),
            chain_hash=str(data.get("chain_hash", "")),
        )


class CanonLawViolationError(RuntimeError):
    """Raised when a Canon Law 1 runtime audit fails in strict/raising mode."""

    exit_code: int = INPUT_PURITY_EXIT_CODE

    def __init__(self, receipt: CanonLawAuditReceipt, message: str | None = None) -> None:
        self.receipt = receipt
        self.exit_code = INPUT_PURITY_EXIT_CODE
        if message is None:
            codes = ", ".join(v.code for v in receipt.violations) or "UNKNOWN"
            message = f"Canon Law 1 violation (exit_code={INPUT_PURITY_EXIT_CODE}): {codes}"
        super().__init__(message)


def compute_canon_receipt_hash(
    receipt_dict: Mapping[str, Any],
    prev_hash: str = GENESIS_PREV_HASH,
) -> str:
    """Compute deterministic SHA-256 chain hash for a Canon Law audit receipt."""
    return compute_receipt_chain_hash(receipt_dict, prev_hash)


def _build_receipt(
    *,
    mode: str,
    processes_audited: int,
    envelopes_audited: int,
    violations: Sequence[CanonLawViolation],
    verification_level: str,
    prev_hash: str = GENESIS_PREV_HASH,
    timestamp_utc: str | None = None,
) -> CanonLawAuditReceipt:
    v_tuple = tuple(violations)
    ok = len(v_tuple) == 0
    exit_code = 0 if ok else INPUT_PURITY_EXIT_CODE
    ts = timestamp_utc or _utc_now_iso()
    payload: dict[str, Any] = {
        "ok": ok,
        "exit_code": exit_code,
        "mode": mode,
        "processes_audited": processes_audited,
        "envelopes_audited": envelopes_audited,
        "violations": [v.to_dict() for v in v_tuple],
        "verification_level": verification_level,
        "timestamp_utc": ts,
        "prev_hash": prev_hash,
    }
    chain_hash = compute_canon_receipt_hash(payload, prev_hash)
    return CanonLawAuditReceipt(
        ok=ok,
        exit_code=exit_code,
        mode=mode,
        processes_audited=processes_audited,
        envelopes_audited=envelopes_audited,
        violations=v_tuple,
        verification_level=verification_level,
        timestamp_utc=ts,
        prev_hash=prev_hash,
        chain_hash=chain_hash,
    )


def verify_receipt_chain(
    receipts: Sequence[CanonLawAuditReceipt | Mapping[str, Any]],
) -> tuple[bool, list[str]]:
    """Verify SHA-256 hash integrity and ``prev_hash`` linkage across a receipt sequence."""
    errors: list[str] = []
    expected_prev = GENESIS_PREV_HASH

    for index, entry in enumerate(receipts):
        if isinstance(entry, CanonLawAuditReceipt):
            data = entry.to_dict()
        elif isinstance(entry, Mapping):
            data = dict(entry)
        else:
            errors.append(f"entry[{index}]: expected CanonLawAuditReceipt or mapping, got {type(entry).__name__}")
            continue

        actual_prev = data.get("prev_hash")
        if actual_prev != expected_prev:
            errors.append(
                f"entry[{index}]: prev_hash mismatch (expected {expected_prev!r}, got {actual_prev!r})"
            )

        actual_hash = data.get("chain_hash")
        if not isinstance(actual_hash, str) or not actual_hash:
            errors.append(f"entry[{index}]: missing or empty chain_hash")
            expected_prev = ""
            continue

        computed = compute_canon_receipt_hash(data, expected_prev)
        if actual_hash != computed:
            errors.append(
                f"entry[{index}]: chain_hash mismatch (expected {computed!r}, got {actual_hash!r})"
            )
        expected_prev = actual_hash

    return (len(errors) == 0, errors)


class CanonLawAuditChain:
    """Append-only SHA-256 linked chain of ``CanonLawAuditReceipt`` entries."""

    def __init__(self, initial: Sequence[CanonLawAuditReceipt] | None = None) -> None:
        self._receipts: list[CanonLawAuditReceipt] = list(initial) if initial else []

    @property
    def receipts(self) -> tuple[CanonLawAuditReceipt, ...]:
        return tuple(self._receipts)

    @property
    def last_hash(self) -> str:
        if not self._receipts:
            return GENESIS_PREV_HASH
        return self._receipts[-1].chain_hash

    def append(self, receipt: CanonLawAuditReceipt) -> CanonLawAuditReceipt:
        """Append a receipt, re-linking it to ``last_hash`` if needed."""
        expected_prev = self.last_hash
        if receipt.prev_hash != expected_prev:
            receipt = _build_receipt(
                mode=receipt.mode,
                processes_audited=receipt.processes_audited,
                envelopes_audited=receipt.envelopes_audited,
                violations=receipt.violations,
                verification_level=receipt.verification_level,
                prev_hash=expected_prev,
                timestamp_utc=receipt.timestamp_utc,
            )
        self._receipts.append(receipt)
        return receipt

    def record(self, receipt: CanonLawAuditReceipt) -> CanonLawAuditReceipt:
        """Alias for ``append``."""
        return self.append(receipt)

    def verify_chain(self) -> tuple[bool, list[str]]:
        return verify_receipt_chain(self._receipts)

    def to_list(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self._receipts]

    def to_jsonl(self) -> str:
        return "\n".join(json.dumps(item, sort_keys=True, ensure_ascii=False) for item in self.to_list())


def _scan_text_for_violations(
    text: str,
    *,
    pid: int | None = None,
    parent_pid: int | None = None,
) -> list[CanonLawViolation]:
    if not text:
        return []
    violations: list[CanonLawViolation] = []
    seen: set[tuple[str, str]] = set()
    for code, pattern, label in _ALL_BANNED_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        key = (code, label)
        if key in seen:
            continue
        seen.add(key)
        violations.append(
            CanonLawViolation(
                code=code,
                vector=label,
                detail=f"Banned Canon Law 1 shortcut detected: {label}",
                redacted_snippet=_make_redacted_snippet(text, match),
                pid=pid,
                parent_pid=parent_pid,
            )
        )
    return violations


def _snapshot_via_psutil() -> list[ProcessNode] | None:
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        return None
    nodes: list[ProcessNode] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline"]):
        try:
            info = proc.info
            pid = int(info.get("pid") or 0)
            if pid <= 0:
                continue
            ppid = int(info.get("ppid") or 0)
            name = str(info.get("name") or "")
            raw_cmd = info.get("cmdline")
            if isinstance(raw_cmd, (list, tuple)):
                cmdline = " ".join(str(part) for part in raw_cmd)
            elif raw_cmd:
                cmdline = str(raw_cmd)
            else:
                cmdline = ""
            nodes.append(ProcessNode(pid=pid, ppid=ppid, name=name, cmdline=cmdline))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, ValueError):
            continue
    return nodes


def _snapshot_windows_powershell() -> list[ProcessNode]:
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    items = parsed if isinstance(parsed, list) else [parsed]
    nodes: list[ProcessNode] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        pid = int(item.get("ProcessId") or 0)
        if pid <= 0:
            continue
        ppid = int(item.get("ParentProcessId") or 0)
        name = str(item.get("Name") or "")
        cmdline = str(item.get("CommandLine") or "")
        nodes.append(ProcessNode(pid=pid, ppid=ppid, name=name, cmdline=cmdline))
    return nodes


def _snapshot_posix_proc() -> list[ProcessNode]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    nodes: list[ProcessNode] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            lparen = stat_text.find("(")
            name = stat_text[lparen + 1 : rparen] if lparen != -1 and rparen > lparen else ""
            fields = stat_text[rparen + 2 :].split()
            ppid = int(fields[1]) if len(fields) > 1 else 0
            raw_cmd = (entry / "cmdline").read_bytes()
            cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
            nodes.append(ProcessNode(pid=pid, ppid=ppid, name=name, cmdline=cmdline))
        except (OSError, ValueError):
            continue
    return nodes


def _snapshot_posix_ps() -> list[ProcessNode]:
    proc = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,comm=,args="],
        capture_output=True,
        text=True,
        check=False,
    )
    nodes: list[ProcessNode] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        name = parts[2]
        cmdline = parts[3] if len(parts) > 3 else ""
        nodes.append(ProcessNode(pid=pid, ppid=ppid, name=name, cmdline=cmdline))
    return nodes


def snapshot_live_processes() -> list[ProcessNode]:
    """Capture a live snapshot of OS processes with no artificial process-count cap."""
    via_psutil = _snapshot_via_psutil()
    if via_psutil is not None:
        return via_psutil
    if sys.platform == "win32" or os.name == "nt":
        return _snapshot_windows_powershell()
    via_proc = _snapshot_posix_proc()
    if via_proc:
        return via_proc
    return _snapshot_posix_ps()


def audit_command_line(
    command: str | Sequence[str],
    *,
    pid: int | None = None,
    parent_pid: int | None = None,
    prev_hash: str = GENESIS_PREV_HASH,
    verification_level: str = "unit_verified",
) -> CanonLawAuditReceipt:
    """Pre-dispatch audit of a command string or argv sequence."""
    cmd_text = _format_command(command)
    violations = _scan_text_for_violations(cmd_text, pid=pid, parent_pid=parent_pid)
    return _build_receipt(
        mode="pre_dispatch",
        processes_audited=1 if cmd_text else 0,
        envelopes_audited=0,
        violations=violations,
        verification_level=verification_level,
        prev_hash=prev_hash,
    )


def _load_envelope_mapping(
    envelope: Mapping[str, Any] | str | Path,
) -> tuple[Mapping[str, Any] | None, CanonLawViolation | None]:
    if isinstance(envelope, Mapping):
        if not envelope:
            return None, CanonLawViolation(
                code="MALFORMED_ENVELOPE",
                vector="empty_envelope",
                detail="Action envelope mapping is empty",
                redacted_snippet="",
            )
        return envelope, None
    if isinstance(envelope, Path):
        try:
            raw = envelope.read_text(encoding="utf-8")
        except OSError as exc:
            return None, CanonLawViolation(
                code="UNREADABLE_ENVELOPE",
                vector="path_read_error",
                detail=f"Cannot read action envelope file: {exc}",
                redacted_snippet=redact_secrets(str(envelope)),
            )
        envelope = raw
    if isinstance(envelope, str):
        stripped = envelope.lstrip("\ufeff").strip()
        if not stripped:
            return None, CanonLawViolation(
                code="MALFORMED_ENVELOPE",
                vector="empty_envelope",
                detail="Action envelope string is empty",
                redacted_snippet="",
            )
        if not stripped.startswith("{"):
            path = Path(stripped)
            if path.exists() and path.is_file():
                return _load_envelope_mapping(path)
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return None, CanonLawViolation(
                code="MALFORMED_ENVELOPE",
                vector="invalid_json",
                detail=f"Invalid JSON in action envelope: {exc.msg}",
                redacted_snippet=redact_secrets(stripped[:_SNIPPET_DISPLAY_WINDOW]),
            )
        if not isinstance(parsed, Mapping) or not parsed:
            return None, CanonLawViolation(
                code="MALFORMED_ENVELOPE",
                vector="invalid_envelope_type",
                detail="Action envelope JSON must be a non-empty object",
                redacted_snippet=redact_secrets(stripped[:_SNIPPET_DISPLAY_WINDOW]),
            )
        return parsed, None
    return None, CanonLawViolation(
        code="MALFORMED_ENVELOPE",
        vector="invalid_envelope_type",
        detail=f"Expected mapping, JSON string, or Path; got {type(envelope).__name__}",
        redacted_snippet="",
    )


def audit_action_envelope(
    envelope: Mapping[str, Any] | str | Path,
    *,
    prev_hash: str = GENESIS_PREV_HASH,
    verification_level: str = "unit_verified",
) -> CanonLawAuditReceipt:
    """Audit a Ghost Hands action envelope against Canon Law 1 (fail-closed)."""
    mapping, load_error = _load_envelope_mapping(envelope)
    if load_error is not None or mapping is None:
        return _build_receipt(
            mode="pre_dispatch",
            processes_audited=0,
            envelopes_audited=1,
            violations=[load_error] if load_error else [],
            verification_level=verification_level,
            prev_hash=prev_hash,
        )

    violations: list[CanonLawViolation] = []

    # Always scan every string field for banned hollowing signatures.
    for text in _iter_strings(mapping):
        violations.extend(_scan_text_for_violations(text))

    # Deduplicate any identical (code, vector) pairs discovered across nested fields.
    deduped: list[CanonLawViolation] = []
    seen: set[tuple[str, str]] = set()
    for v in violations:
        key = (v.code, v.vector)
        if key not in seen:
            seen.add(key)
            deduped.append(v)
    violations = deduped

    is_read_only = mapping.get("read_only") is True
    backend_raw = mapping.get("backend")
    action_raw = mapping.get("action")

    if not is_read_only:
        if not isinstance(backend_raw, str) or not backend_raw.strip():
            violations.append(
                CanonLawViolation(
                    code="MISSING_BACKEND",
                    vector="backend",
                    detail="Write action envelope must declare a genuine OS hardware backend",
                    redacted_snippet=redact_secrets(json.dumps(dict(mapping), ensure_ascii=False)[:_SNIPPET_DISPLAY_WINDOW]),
                )
            )
        else:
            backend = backend_raw.strip().lower()
            if backend in BANNED_BACKENDS:
                violations.append(
                    CanonLawViolation(
                        code="BANNED_BACKEND",
                        vector=backend,
                        detail=f"Backend '{backend}' is banned under Canon Law 1",
                        redacted_snippet=redact_secrets(backend_raw),
                    )
                )
            elif backend not in EXTENDED_VALID_HARDWARE_BACKENDS:
                violations.append(
                    CanonLawViolation(
                        code="INVALID_BACKEND",
                        vector=backend,
                        detail=f"Backend '{backend}' is not in EXTENDED_VALID_HARDWARE_BACKENDS",
                        redacted_snippet=redact_secrets(backend_raw),
                    )
                )

        if not isinstance(action_raw, str) or not action_raw.strip():
            violations.append(
                CanonLawViolation(
                    code="MISSING_ACTION",
                    vector="action",
                    detail="Write action envelope must declare a valid hardware action",
                    redacted_snippet=redact_secrets(json.dumps(dict(mapping), ensure_ascii=False)[:_SNIPPET_DISPLAY_WINDOW]),
                )
            )
        else:
            action = action_raw.strip().lower()
            if action not in VALID_HARDWARE_ACTIONS:
                violations.append(
                    CanonLawViolation(
                        code="INVALID_ACTION",
                        vector=action,
                        detail=f"Action '{action}' is not in VALID_HARDWARE_ACTIONS",
                        redacted_snippet=redact_secrets(action_raw),
                    )
                )
    elif isinstance(backend_raw, str) and backend_raw.strip().lower() in BANNED_BACKENDS:
        backend = backend_raw.strip().lower()
        violations.append(
            CanonLawViolation(
                code="BANNED_BACKEND",
                vector=backend,
                detail=f"Backend '{backend}' is banned under Canon Law 1 even when read_only=True",
                redacted_snippet=redact_secrets(backend_raw),
            )
        )

    return _build_receipt(
        mode="pre_dispatch",
        processes_audited=0,
        envelopes_audited=1,
        violations=violations,
        verification_level=verification_level,
        prev_hash=prev_hash,
    )


def audit_process_tree(
    root_pid: int,
    *,
    process_provider: Callable[[], Sequence[ProcessNode]] | None = None,
    include_root: bool = True,
    prev_hash: str = GENESIS_PREV_HASH,
    verification_level: str | None = None,
) -> CanonLawAuditReceipt:
    """Iteratively audit an arbitrary-depth OS process tree rooted at ``root_pid``."""
    vlevel = verification_level or ("live_verified" if process_provider is None else "unit_verified")

    if not isinstance(root_pid, int) or isinstance(root_pid, bool) or root_pid <= 0:
        return _build_receipt(
            mode="process_tree",
            processes_audited=0,
            envelopes_audited=0,
            violations=[
                CanonLawViolation(
                    code="INVALID_ROOT_PID",
                    vector="root_pid",
                    detail=f"root_pid must be a positive integer, got {root_pid!r}",
                    redacted_snippet=str(root_pid),
                )
            ],
            verification_level=vlevel,
            prev_hash=prev_hash,
        )

    provider = process_provider if process_provider is not None else snapshot_live_processes
    nodes = list(provider())
    by_pid: dict[int, ProcessNode] = {n.pid: n for n in nodes}
    children: dict[int, list[ProcessNode]] = {}
    for node in nodes:
        children.setdefault(node.ppid, []).append(node)

    if include_root and root_pid not in by_pid:
        return _build_receipt(
            mode="process_tree",
            processes_audited=0,
            envelopes_audited=0,
            violations=[
                CanonLawViolation(
                    code="ROOT_PID_NOT_FOUND",
                    vector="root_pid",
                    detail=f"Root PID {root_pid} was not found in process snapshot",
                    redacted_snippet=str(root_pid),
                    pid=root_pid,
                )
            ],
            verification_level=vlevel,
            prev_hash=prev_hash,
        )

    # Iterative BFS with cycle-safe visited set (zero depth/breadth caps).
    visited: set[int] = set()
    queue: deque[int] = deque()
    if include_root and root_pid in by_pid:
        queue.append(root_pid)
        visited.add(root_pid)
    else:
        for child in children.get(root_pid, ()):
            if child.pid not in visited:
                visited.add(child.pid)
                queue.append(child.pid)

    violations: list[CanonLawViolation] = []
    audited_count = 0

    while queue:
        current_pid = queue.popleft()
        node = by_pid.get(current_pid)
        if node is not None:
            audited_count += 1
            surface = f"{node.name} {node.cmdline}".strip()
            violations.extend(
                _scan_text_for_violations(surface, pid=node.pid, parent_pid=node.ppid)
            )
        for child in children.get(current_pid, ()):
            if child.pid not in visited:
                visited.add(child.pid)
                queue.append(child.pid)

    return _build_receipt(
        mode="process_tree",
        processes_audited=audited_count,
        envelopes_audited=0,
        violations=violations,
        verification_level=vlevel,
        prev_hash=prev_hash,
    )


class CanonLawExecutionGuard:
    """Context manager auditing process trees, commands, and action envelopes."""

    def __init__(
        self,
        root_pid: int | None = None,
        *,
        process_provider: Callable[[], Sequence[ProcessNode]] | None = None,
        raise_on_violation: bool = False,
        include_root: bool = True,
    ) -> None:
        self.root_pid = os.getpid() if root_pid is None else root_pid
        self.process_provider = process_provider
        self.raise_on_violation = raise_on_violation
        self.include_root = include_root
        self._chain = CanonLawAuditChain()

    @property
    def chain(self) -> CanonLawAuditChain:
        return self._chain

    @property
    def receipts(self) -> tuple[CanonLawAuditReceipt, ...]:
        return self._chain.receipts

    def _record_and_maybe_raise(self, receipt: CanonLawAuditReceipt) -> CanonLawAuditReceipt:
        recorded = self._chain.append(receipt)
        if self.raise_on_violation and not recorded.ok:
            raise CanonLawViolationError(recorded)
        return recorded

    def audit_now(self) -> CanonLawAuditReceipt:
        receipt = audit_process_tree(
            self.root_pid,
            process_provider=self.process_provider,
            include_root=self.include_root,
            prev_hash=self._chain.last_hash,
        )
        return self._record_and_maybe_raise(receipt)

    def audit_envelope(self, envelope: Mapping[str, Any] | str | Path) -> CanonLawAuditReceipt:
        receipt = audit_action_envelope(envelope, prev_hash=self._chain.last_hash)
        return self._record_and_maybe_raise(receipt)

    def audit_command(self, command: str | Sequence[str]) -> CanonLawAuditReceipt:
        receipt = audit_command_line(command, prev_hash=self._chain.last_hash)
        return self._record_and_maybe_raise(receipt)

    def __enter__(self) -> Self:
        self.audit_now()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        self.audit_now()
        return False


def run_audited_subprocess(
    argv: Sequence[str],
    *,
    check_pre_dispatch: bool = True,
    poll_interval_s: float = 0.02,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, CanonLawAuditReceipt]:
    """Run a subprocess under live Canon Law 1 process-tree auditing."""
    argv_list = [str(a) for a in argv]
    if check_pre_dispatch:
        pre_receipt = audit_command_line(argv_list, verification_level="unit_verified")
        if not pre_receipt.ok:
            return None, pre_receipt

    proc = subprocess.Popen(
        argv_list,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
    )

    start = time.monotonic()
    last_receipt: CanonLawAuditReceipt | None = None
    all_violations: list[CanonLawViolation] = []
    seen_violations: set[tuple[str, str, int | None]] = set()
    max_processes = 0

    try:
        while True:
            tree_receipt = audit_process_tree(
                proc.pid,
                include_root=True,
                verification_level="live_verified",
            )
            last_receipt = tree_receipt
            max_processes = max(max_processes, tree_receipt.processes_audited)

            if not tree_receipt.ok:
                real_violations = [
                    v for v in tree_receipt.violations if v.code != "ROOT_PID_NOT_FOUND"
                ]
                if real_violations:
                    for v in real_violations:
                        key = (v.code, v.vector, v.pid)
                        if key not in seen_violations:
                            seen_violations.add(key)
                            all_violations.append(v)
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    receipt = _build_receipt(
                        mode="process_tree",
                        processes_audited=max_processes,
                        envelopes_audited=0,
                        violations=all_violations,
                        verification_level="live_verified",
                    )
                    return None, receipt

            if proc.poll() is not None:
                break
            if timeout is not None and (time.monotonic() - start) >= timeout:
                proc.kill()
                proc.wait(timeout=2.0)
                raise subprocess.TimeoutExpired(argv_list, timeout)
            time.sleep(max(0.0, poll_interval_s))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)

    stdout, stderr = proc.communicate()
    completed = subprocess.CompletedProcess(
        args=argv_list,
        returncode=proc.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
    )
    final_receipt = _build_receipt(
        mode="process_tree",
        processes_audited=max(max_processes, 1),
        envelopes_audited=0,
        violations=all_violations,
        verification_level=last_receipt.verification_level if last_receipt else "live_verified",
    )
    return completed, final_receipt


def audit_trace_bundle(target: Path | str) -> CanonLawAuditReceipt:
    """Verify SHA-256 chain integrity and Canon Law 1 compliance of a JSON/JSONL trace bundle."""
    path = Path(target)
    if not path.exists():
        return _build_receipt(
            mode="trace_bundle",
            processes_audited=0,
            envelopes_audited=0,
            violations=[
                CanonLawViolation(
                    code="MISSING_BUNDLE",
                    vector="path",
                    detail=f"Trace bundle file does not exist: {path}",
                    redacted_snippet=redact_secrets(str(path)),
                )
            ],
            verification_level="unit_verified",
        )

    try:
        raw = path.read_text(encoding="utf-8").lstrip("\ufeff").strip()
    except OSError as exc:
        return _build_receipt(
            mode="trace_bundle",
            processes_audited=0,
            envelopes_audited=0,
            violations=[
                CanonLawViolation(
                    code="UNREADABLE_BUNDLE",
                    vector="path",
                    detail=f"Cannot read trace bundle file: {exc}",
                    redacted_snippet=redact_secrets(str(path)),
                )
            ],
            verification_level="unit_verified",
        )

    if not raw:
        return _build_receipt(
            mode="trace_bundle",
            processes_audited=0,
            envelopes_audited=0,
            violations=[
                CanonLawViolation(
                    code="EMPTY_BUNDLE",
                    vector="content",
                    detail="Trace bundle file is empty",
                    redacted_snippet=redact_secrets(str(path)),
                )
            ],
            verification_level="unit_verified",
        )

    entries: list[Mapping[str, Any]] = []
    violations: list[CanonLawViolation] = []

    if path.suffix.lower() == ".jsonl":
        for lineno, line in enumerate(raw.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                violations.append(
                    CanonLawViolation(
                        code="MALFORMED_BUNDLE",
                        vector="invalid_jsonl",
                        detail=f"Invalid JSON at line {lineno}: {exc.msg}",
                        redacted_snippet=redact_secrets(stripped[:_SNIPPET_DISPLAY_WINDOW]),
                    )
                )
                continue
            if not isinstance(parsed, Mapping):
                violations.append(
                    CanonLawViolation(
                        code="MALFORMED_BUNDLE",
                        vector="invalid_entry_type",
                        detail=f"Line {lineno} must be a JSON object",
                        redacted_snippet=redact_secrets(stripped[:_SNIPPET_DISPLAY_WINDOW]),
                    )
                )
                continue
            entries.append(parsed)
    else:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return _build_receipt(
                mode="trace_bundle",
                processes_audited=0,
                envelopes_audited=0,
                violations=[
                    CanonLawViolation(
                        code="MALFORMED_BUNDLE",
                        vector="invalid_json",
                        detail=f"Invalid JSON in trace bundle: {exc.msg}",
                        redacted_snippet=redact_secrets(raw[:_SNIPPET_DISPLAY_WINDOW]),
                    )
                ],
                verification_level="unit_verified",
            )
        if isinstance(parsed, list):
            for idx, item in enumerate(parsed):
                if isinstance(item, Mapping):
                    entries.append(item)
                else:
                    violations.append(
                        CanonLawViolation(
                            code="MALFORMED_BUNDLE",
                            vector="invalid_entry_type",
                            detail=f"Entry {idx} must be a JSON object",
                            redacted_snippet=redact_secrets(str(item)[:_SNIPPET_DISPLAY_WINDOW]),
                        )
                    )
        elif isinstance(parsed, Mapping):
            entries.append(parsed)
        else:
            return _build_receipt(
                mode="trace_bundle",
                processes_audited=0,
                envelopes_audited=0,
                violations=[
                    CanonLawViolation(
                        code="MALFORMED_BUNDLE",
                        vector="invalid_root_type",
                        detail="Trace bundle JSON must be an object or array of objects",
                        redacted_snippet=redact_secrets(raw[:_SNIPPET_DISPLAY_WINDOW]),
                    )
                ],
                verification_level="unit_verified",
            )

    if entries:
        chain_ok, chain_errors = verify_receipt_chain(entries)
        if not chain_ok:
            for err in chain_errors:
                violations.append(
                    CanonLawViolation(
                        code="CHAIN_INTEGRITY_FAILED",
                        vector="sha256_chain",
                        detail=err,
                        redacted_snippet=redact_secrets(err[:_SNIPPET_DISPLAY_WINDOW]),
                    )
                )

    for idx, entry in enumerate(entries):
        if entry.get("ok") is False:
            violations.append(
                CanonLawViolation(
                    code="ENTRY_FAILED",
                    vector="receipt_ok_false",
                    detail=f"Trace bundle entry[{idx}] recorded ok=False",
                    redacted_snippet=redact_secrets(json.dumps(dict(entry), ensure_ascii=False)[:_SNIPPET_DISPLAY_WINDOW]),
                )
            )
        for text in _iter_strings(entry):
            violations.extend(_scan_text_for_violations(text))

    return _build_receipt(
        mode="trace_bundle",
        processes_audited=0,
        envelopes_audited=len(entries),
        violations=violations,
        verification_level="unit_verified",
    )
