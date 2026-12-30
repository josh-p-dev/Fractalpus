"""Witness-scar auto-verifier for Cross-Harness Astra Peer Sniper Pool v2.

Compiles confirmed P0/P1 findings into receipt-verified witness scars with exact
``file:line`` provenance and a reproducible verification command/check receipt.
Unverified findings are separated cleanly (``unverified_finding``) with an
explicit failure/missing-receipt reason so they never masquerade as verified
scars or silently block merges.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.infra.subprocess_util import (
    headless_subprocess_kwargs as windows_silent_subprocess_kwargs,
)

_FILE_LINE_RE = re.compile(
    r"(?<![\w./\\])([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_]+):(\d+)(?:-\d+)?"
)
_SAFE_EXECUTABLES: frozenset[str] = frozenset(
    {"python", "python3", "pytest", "ruff", "git"}
)
_SHELL_META_RE = re.compile(r"[;&|`$<>]")
_VERIFY_TIMEOUT_S = 30


@dataclass(frozen=True)
class CommandReceipt:
    """Bounded execution receipt for a witness verification command."""

    command: list[str]
    exit_code: int
    stdout_excerpt: str
    stderr_excerpt: str
    receipt_sha256: str
    verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "exit_code": int(self.exit_code),
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "receipt_sha256": self.receipt_sha256,
            "verified": bool(self.verified),
        }


@dataclass(frozen=True)
class WitnessScar:
    """Receipt-verified P0/P1 witness scar with exact file:line provenance."""

    scar_id: str
    severity: str
    title: str
    file_path: str
    line: int
    snippet: str
    file_sha256: str
    status: str = "verified_scar"
    command_receipt: CommandReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "severity": self.severity,
            "title": self.title,
            "file_path": self.file_path,
            "line": int(self.line),
            "location": f"{self.file_path}:{self.line}",
            "snippet": self.snippet,
            "file_sha256": self.file_sha256,
            "status": self.status,
            "command_receipt": self.command_receipt.to_dict() if self.command_receipt else None,
        }


@dataclass(frozen=True)
class UnverifiedFinding:
    """Finding that failed witness-scar verification (never blocks silently)."""

    severity: str
    title: str
    status: str = "unverified_finding"
    failure_reason: str = ""
    file_path: str = ""
    line: int | None = None
    command_receipt: CommandReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "title": self.title,
            "status": self.status,
            "failure_reason": self.failure_reason,
            "file_path": self.file_path,
            "line": self.line,
            "command_receipt": self.command_receipt.to_dict() if self.command_receipt else None,
        }


@dataclass(frozen=True)
class WitnessVerificationResult:
    """Partitioned witness verification output."""

    verified_scars: list[WitnessScar] = field(default_factory=list)
    unverified_findings: list[UnverifiedFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified_scars": [s.to_dict() for s in self.verified_scars],
            "unverified_findings": [u.to_dict() for u in self.unverified_findings],
            "verified_count": len(self.verified_scars),
            "unverified_count": len(self.unverified_findings),
        }


def _extract_file_and_line(finding: Mapping[str, Any]) -> tuple[str, int | None]:
    raw_file = str(finding.get("file") or finding.get("file_path") or "").strip()
    raw_line = finding.get("line")
    if raw_file and isinstance(raw_line, int) and raw_line >= 1:
        return raw_file.replace("\\", "/").lstrip("./"), raw_line

    # Check location field ("path/to/file.py:42")
    location = str(finding.get("location") or "").strip()
    if location:
        m = _FILE_LINE_RE.search(location)
        if m:
            return m.group(1).replace("\\", "/").lstrip("./"), int(m.group(2))

    # Fallback: scan counterexample / evidence / title
    for key in ("counterexample", "evidence", "title"):
        text = str(finding.get(key) or "")
        m = _FILE_LINE_RE.search(text)
        if m:
            return m.group(1).replace("\\", "/").lstrip("./"), int(m.group(2))
    return raw_file.replace("\\", "/").lstrip("./"), None


def _read_grounded_snippet(
    repo_root: Path, rel_path: str, line: int, *, context_lines: int = 1
) -> tuple[str | None, str, str]:
    """Verify ``rel_path:line`` exists inside ``repo_root`` and return snippet + sha256."""
    root = repo_root.resolve()
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None, "", f"path_outside_repo:{rel_path}"
    if not candidate.is_file():
        return None, "", f"file_not_found:{rel_path}"
    try:
        raw_bytes = candidate.read_bytes()
        lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        return None, "", f"file_unreadable:{exc}"
    if line < 1 or line > len(lines):
        return None, "", f"line_out_of_range:{rel_path}:{line} (max {len(lines)})"

    start = max(0, line - 1 - context_lines)
    end = min(len(lines), line + context_lines)
    snippet = "\n".join(f"{idx + 1}: {lines[idx]}" for idx in range(start, end))
    file_sha = hashlib.sha256(raw_bytes).hexdigest()[:16]
    return snippet, file_sha, ""


def _parse_safe_command(raw_cmd: Any) -> tuple[list[str] | None, str]:
    """Validate a verification command as a safe, non-shell argv list."""
    if raw_cmd is None:
        return None, "missing_verification_command"
    if isinstance(raw_cmd, str):
        stripped = raw_cmd.strip()
        if not stripped:
            return None, "missing_verification_command"
        if _SHELL_META_RE.search(stripped):
            return None, "unsafe_shell_metacharacters_in_command"
        try:
            argv = shlex.split(stripped, posix=True)
        except ValueError as exc:
            return None, f"invalid_command_syntax:{exc}"
    elif isinstance(raw_cmd, (list, tuple)) and all(isinstance(x, str) for x in raw_cmd):
        argv = [x for x in raw_cmd if x]
        if any(_SHELL_META_RE.search(tok) for tok in argv):
            return None, "unsafe_shell_metacharacters_in_command"
    else:
        return None, "invalid_verification_command_type"

    if not argv:
        return None, "missing_verification_command"

    exe_name = Path(argv[0]).name.lower()
    exe_name = exe_name.removesuffix(".exe")
    if exe_name not in _SAFE_EXECUTABLES:
        return None, f"disallowed_verification_executable:{exe_name}"
    if exe_name in ("python", "python3"):
        argv = [sys.executable, *argv[1:]]
    return argv, ""


def _execute_verification_command(
    argv: list[str],
    *,
    repo_root: Path,
    expected_exit_code: int = 0,
    timeout_s: int = _VERIFY_TIMEOUT_S,
) -> tuple[CommandReceipt, str]:
    """Run a bounded verification command without shell=True and build a receipt."""
    try:
        proc = subprocess.run(
            argv,
            check=False,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        digest = hashlib.sha256(f"timeout:{argv}".encode()).hexdigest()[:16]
        return (
            CommandReceipt(
                command=argv,
                exit_code=124,
                stdout_excerpt="",
                stderr_excerpt="timeout",
                receipt_sha256=digest,
                verified=False,
            ),
            "verification_command_timeout",
        )
    except OSError as exc:
        digest = hashlib.sha256(f"oserror:{argv}:{exc}".encode()).hexdigest()[:16]
        return (
            CommandReceipt(
                command=argv,
                exit_code=127,
                stdout_excerpt="",
                stderr_excerpt=str(exc)[:240],
                receipt_sha256=digest,
                verified=False,
            ),
            f"verification_command_oserror:{exc}",
        )

    stdout_excerpt = (proc.stdout or "").strip()[:400]
    stderr_excerpt = (proc.stderr or "").strip()[:400]
    verified = proc.returncode == expected_exit_code
    payload = f"{argv}|{proc.returncode}|{stdout_excerpt}|{stderr_excerpt}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    receipt = CommandReceipt(
        command=argv,
        exit_code=proc.returncode,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        receipt_sha256=digest,
        verified=verified,
    )
    if not verified:
        return receipt, f"verification_command_failed:exit={proc.returncode} expected={expected_exit_code}"
    return receipt, ""


def verify_astra_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    timeout_s: int = _VERIFY_TIMEOUT_S,
) -> WitnessVerificationResult:
    """Verify Astra P0/P1 findings into receipt-verified scars vs unverified findings."""
    root = Path(repo_root).resolve()
    verified_scars: list[WitnessScar] = []
    unverified_findings: list[UnverifiedFinding] = []

    for item in findings:
        severity = str(item.get("severity") or "P1").upper()
        title = str(item.get("title") or "untitled_finding").strip()
        rel_path, line = _extract_file_and_line(item)

        if not rel_path or line is None:
            unverified_findings.append(
                UnverifiedFinding(
                    severity=severity,
                    title=title,
                    failure_reason="missing_file_line_provenance",
                    file_path=rel_path,
                    line=line,
                )
            )
            continue

        snippet, file_sha, snippet_err = _read_grounded_snippet(root, rel_path, line)
        if snippet is None:
            unverified_findings.append(
                UnverifiedFinding(
                    severity=severity,
                    title=title,
                    failure_reason=snippet_err,
                    file_path=rel_path,
                    line=line,
                )
            )
            continue

        raw_cmd = item.get("verify_command") or item.get("witness_command")
        argv, cmd_err = _parse_safe_command(raw_cmd)
        if argv is None:
            unverified_findings.append(
                UnverifiedFinding(
                    severity=severity,
                    title=title,
                    failure_reason=cmd_err,
                    file_path=rel_path,
                    line=line,
                )
            )
            continue

        expected_rc = int(item.get("expected_exit_code", 0))
        receipt, exec_err = _execute_verification_command(
            argv,
            repo_root=root,
            expected_exit_code=expected_rc,
            timeout_s=timeout_s,
        )
        if not receipt.verified:
            unverified_findings.append(
                UnverifiedFinding(
                    severity=severity,
                    title=title,
                    failure_reason=exec_err,
                    file_path=rel_path,
                    line=line,
                    command_receipt=receipt,
                )
            )
            continue

        scar_seed = f"{severity}|{rel_path}:{line}|{title}|{receipt.receipt_sha256}"
        scar_id = f"scar-astra-{hashlib.sha256(scar_seed.encode('utf-8')).hexdigest()[:12]}"
        verified_scars.append(
            WitnessScar(
                scar_id=scar_id,
                severity=severity,
                title=title,
                file_path=rel_path,
                line=line,
                snippet=snippet,
                file_sha256=file_sha,
                command_receipt=receipt,
            )
        )

    return WitnessVerificationResult(
        verified_scars=verified_scars,
        unverified_findings=unverified_findings,
    )


@dataclass(frozen=True)
class WitnessVerdict:
    """Aggregated merge-gate verdict derived from witness verification output."""

    decision: str  # approve | advisory_unverified | block_verified_scar | degraded_pass
    blocks_merge: bool
    verdict_sha256: str
    verified_scar_count: int
    unverified_finding_count: int
    blocking_scar_ids: list[str] = field(default_factory=list)
    risk_band: str = "medium"
    degraded_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "blocks_merge": self.blocks_merge,
            "verdict_sha256": self.verdict_sha256,
            "verified_scar_count": self.verified_scar_count,
            "unverified_finding_count": self.unverified_finding_count,
            "blocking_scar_ids": list(self.blocking_scar_ids),
            "risk_band": self.risk_band,
            "degraded_reason": self.degraded_reason,
        }


def aggregate_witness_verdict(
    verification: WitnessVerificationResult,
    *,
    risk_band: str = "medium",
    degraded_reason: str = "",
) -> WitnessVerdict:
    """Aggregate a ``WitnessVerificationResult`` into a deterministic ``WitnessVerdict``."""
    verified_scar_count = len(verification.verified_scars)
    unverified_finding_count = len(verification.unverified_findings)
    blocking_scar_ids = [
        s.scar_id
        for s in verification.verified_scars
        if str(s.severity).upper() in ("P0", "P1")
    ]

    if degraded_reason:
        decision = "degraded_pass"
        blocks_merge = False
        blocking_scar_ids = []
    elif blocking_scar_ids:
        decision = "block_verified_scar"
        blocks_merge = True
    elif verification.unverified_findings:
        decision = "advisory_unverified"
        blocks_merge = False
    else:
        decision = "approve"
        blocks_merge = False

    verdict_payload = (
        f"{decision}|{blocks_merge}|{risk_band}|{degraded_reason}|"
        f"{verified_scar_count}|{unverified_finding_count}|{','.join(blocking_scar_ids)}"
    )
    verdict_sha256 = hashlib.sha256(verdict_payload.encode("utf-8")).hexdigest()

    return WitnessVerdict(
        decision=decision,
        blocks_merge=blocks_merge,
        verdict_sha256=verdict_sha256,
        verified_scar_count=verified_scar_count,
        unverified_finding_count=unverified_finding_count,
        blocking_scar_ids=blocking_scar_ids,
        risk_band=risk_band,
        degraded_reason=degraded_reason,
    )

