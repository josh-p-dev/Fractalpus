"""Cohesive pure & transport helper cells extracted from ``live_bus_fault_suite.py``.

GQ-3 #9165 (Epic #9159) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.chaos.live_bus_fault_suite``
  at module load time. Pure Python 3.10+ stdlib only.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

__all__ = [
    "ChaosHttpTransport",
    "ChaosScenarioReceipt",
    "ChaosSuiteReport",
    "canonical_json",
    "compute_chain_hash",
    "extract_lock_pid",
    "heal_stale_git_index_lock",
    "is_pid_alive",
    "render_markdown_report",
    "sha256_hex",
    "start_loopback_server",
    "utc_now_iso",
    "verify_report_chain",
]


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_json(payload: Any) -> str:
    """Serialize ``payload`` deterministically for SHA-256 hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data: str) -> str:
    """Return lowercase hex SHA-256 digest for UTF-8 text."""
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ChaosScenarioReceipt:
    """Tamper-evident receipt for a single chaos fault-injection scenario."""

    scenario_id: str
    fault_type: str
    injected_fault: str
    recovery_action: str
    recovered: bool
    recovery_ms: float
    invariants_preserved: list[str]
    evidence_class: str
    details: dict[str, Any] = field(default_factory=dict)
    receipt_sha256: str = ""

    def compute_hash(self) -> str:
        body = {
            "scenario_id": self.scenario_id,
            "fault_type": self.fault_type,
            "injected_fault": self.injected_fault,
            "recovery_action": self.recovery_action,
            "recovered": self.recovered,
            "recovery_ms": self.recovery_ms,
            "invariants_preserved": list(self.invariants_preserved),
            "evidence_class": self.evidence_class,
            "details": self.details,
        }
        return sha256_hex(canonical_json(body))

    def with_hash(self) -> ChaosScenarioReceipt:
        return ChaosScenarioReceipt(
            scenario_id=self.scenario_id,
            fault_type=self.fault_type,
            injected_fault=self.injected_fault,
            recovery_action=self.recovery_action,
            recovered=self.recovered,
            recovery_ms=self.recovery_ms,
            invariants_preserved=list(self.invariants_preserved),
            evidence_class=self.evidence_class,
            details=dict(self.details),
            receipt_sha256=self.compute_hash(),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ChaosSuiteReport:
    """Aggregated report across all executed chaos scenarios with SHA-256 chain."""

    schema_version: str
    timestamp_utc: str
    sandbox_dir: str
    passed: bool
    total_scenarios: int
    recovered_count: int
    failed_count: int
    total_recovery_ms: float
    receipts: list[ChaosScenarioReceipt]
    chain_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "sandbox_dir": self.sandbox_dir,
            "passed": self.passed,
            "total_scenarios": self.total_scenarios,
            "recovered_count": self.recovered_count,
            "failed_count": self.failed_count,
            "total_recovery_ms": self.total_recovery_ms,
            "receipts": [r.to_dict() for r in self.receipts],
            "chain_sha256": self.chain_sha256,
        }


def compute_chain_hash(receipts: list[dict[str, Any]]) -> str:
    """Compute chained SHA-256 digest over ordered scenario receipts."""
    running = "genesis"
    for item in receipts:
        receipt_hash = str(item.get("receipt_sha256", ""))
        running = sha256_hex(f"{running}:{receipt_hash}")
    return running


def verify_report_chain(report: ChaosSuiteReport | dict[str, Any]) -> bool:
    """Verify every receipt's SHA-256 digest and the report's overall chain hash."""
    data = report.to_dict() if isinstance(report, ChaosSuiteReport) else dict(report)
    receipts = data.get("receipts")
    if not isinstance(receipts, list):
        return False

    for raw in receipts:
        if not isinstance(raw, dict):
            return False
        expected_body = {
            "scenario_id": raw.get("scenario_id"),
            "fault_type": raw.get("fault_type"),
            "injected_fault": raw.get("injected_fault"),
            "recovery_action": raw.get("recovery_action"),
            "recovered": raw.get("recovered"),
            "recovery_ms": raw.get("recovery_ms"),
            "invariants_preserved": raw.get("invariants_preserved"),
            "evidence_class": raw.get("evidence_class"),
            "details": raw.get("details"),
        }
        recomputed = sha256_hex(canonical_json(expected_body))
        if recomputed != raw.get("receipt_sha256"):
            return False

    expected_chain = compute_chain_hash(receipts)
    return expected_chain == data.get("chain_sha256")


def render_markdown_report(report: ChaosSuiteReport | dict[str, Any]) -> str:
    """Render a human-readable Markdown report from a ``ChaosSuiteReport``."""
    data = report.to_dict() if isinstance(report, ChaosSuiteReport) else dict(report)
    status_label = "PASS" if data.get("passed") else "FAIL"
    chain_ok = verify_report_chain(data)
    receipts = data.get("receipts", [])

    lines: list[str] = [
        "# Axis D Live Chaos Fault-Injection Report",
        "",
        f"- **Status:** `{status_label}`",
        f"- **Schema Version:** `{data.get('schema_version')}`",
        f"- **Timestamp (UTC):** `{data.get('timestamp_utc')}`",
        (
            f"- **Recovered:** `{data.get('recovered_count')}/{data.get('total_scenarios')}` "
            f"(failed: `{data.get('failed_count')}`)"
        ),
        f"- **Total Recovery Time:** `{data.get('total_recovery_ms')} ms`",
        f"- **Chain SHA-256:** `{data.get('chain_sha256')}` (verified: `{chain_ok}`)",
        "",
        "## Scenario Results",
        "",
        "| # | Scenario | Status | Recovery (ms) | Evidence Class | Receipt SHA-256 |",
        "| - | -------- | ------ | ------------- | -------------- | --------------- |",
    ]

    for idx, item in enumerate(receipts, start=1):
        rec_status = "PASS" if item.get("recovered") else "FAIL"
        sha_short = str(item.get("receipt_sha256", ""))[:12]
        lines.append(
            f"| {idx} | `{item.get('scenario_id')}` | `{rec_status}` | "
            f"{item.get('recovery_ms')} | `{item.get('evidence_class')}` | `{sha_short}` |"
        )

    lines.extend(["", "## Scenario Details", ""])
    for item in receipts:
        rec_status = "PASS" if item.get("recovered") else "FAIL"
        lines.append(f"### `{item.get('scenario_id')}` ({rec_status})")
        lines.append(f"- **Fault Type:** `{item.get('fault_type')}`")
        lines.append(f"- **Injected Fault:** {item.get('injected_fault')}")
        lines.append(f"- **Recovery Action:** {item.get('recovery_action')}")
        invariants = item.get("invariants_preserved") or []
        if invariants:
            inv_str = ", ".join(f"`{inv}`" for inv in invariants)
            lines.append(f"- **Invariants Preserved:** {inv_str}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


class ChaosHttpTransport:
    """Stdlib HTTP transport honoring Retry-After and exponential backoff."""

    def __init__(
        self,
        *,
        enable_retry_backoff: bool = True,
        base_backoff_s: float = 0.02,
        retry_budget_s: float = 2.0,
    ) -> None:
        self.enable_retry_backoff = enable_retry_backoff
        self.base_backoff_s = max(0.001, float(base_backoff_s))
        self.retry_budget_s = max(0.05, float(retry_budget_s))

    def post_json(
        self, url: str, payload: dict[str, Any], *, timeout_s: float = 5.0
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        attempts = 0
        backoff_delays: list[float] = []
        deadline = time.monotonic() + self.retry_budget_s

        while True:
            attempts += 1
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    raw = resp.read().decode("utf-8")
                    return {
                        "status": resp.status,
                        "attempts": attempts,
                        "backoff_delays_s": backoff_delays,
                        "body": json.loads(raw) if raw else {},
                    }
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and self.enable_retry_backoff:
                    retry_after_hdr = exc.headers.get("Retry-After") if exc.headers else None
                    delay_s = self.base_backoff_s * (2 ** (attempts - 1))
                    if retry_after_hdr is not None:
                        try:
                            delay_s = max(0.0, float(retry_after_hdr))
                        except ValueError:
                            pass
                    if time.monotonic() + delay_s > deadline:
                        return {
                            "status": exc.code,
                            "attempts": attempts,
                            "backoff_delays_s": backoff_delays,
                            "error": f"HTTP {exc.code}: retry budget exhausted",
                        }
                    backoff_delays.append(round(delay_s, 4))
                    time.sleep(delay_s)
                    continue
                return {
                    "status": exc.code,
                    "attempts": attempts,
                    "backoff_delays_s": backoff_delays,
                    "error": f"HTTP {exc.code}: {exc.reason}",
                }


def start_loopback_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    """Start an ephemeral loopback HTTP server on a daemon thread."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://{host}:{port}"


def is_pid_alive(pid: int) -> bool:
    """Return True iff the given positive process ID is currently alive on this OS."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False
    return True


def extract_lock_pid(lock_path: Path) -> int | None:
    """Parse an owning PID from a JSON or plain-integer lock file."""
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            pid_val = parsed.get("pid")
            if isinstance(pid_val, int) and not isinstance(pid_val, bool):
                return pid_val
    except (ValueError, TypeError):
        pass
    try:
        return int(raw)
    except ValueError:
        return None


def heal_stale_git_index_lock(
    lock_path: Path,
    *,
    stale_after_s: float = 30.0,
    backoff_s: float = 0.05,
    max_wait_s: float = 0.25,
) -> dict[str, Any]:
    """Safely reclaim a stale git index.lock only when old and not held by a live PID."""
    lock_path = Path(lock_path)
    if not lock_path.exists():
        return {
            "healed": False,
            "action": "no_lock",
            "lock_exists": False,
            "reason": "lock_not_found",
            "backoff_attempts": 0,
        }

    pid = extract_lock_pid(lock_path)
    age_s = max(0.0, time.time() - lock_path.stat().st_mtime)
    is_stale = age_s >= stale_after_s
    pid_alive = is_pid_alive(pid) if pid is not None else False

    if (not is_stale) or pid_alive:
        backoff_attempts = 0
        deadline = time.monotonic() + max(0.0, max_wait_s)
        while time.monotonic() < deadline:
            backoff_attempts += 1
            time.sleep(max(0.0, backoff_s))
            if not lock_path.exists():
                return {
                    "healed": False,
                    "action": "lock_released_during_backoff",
                    "reason": "released_externally",
                    "lock_exists": False,
                    "pid": pid,
                    "age_s": round(age_s, 3),
                    "backoff_attempts": backoff_attempts,
                }
        return {
            "healed": False,
            "action": "refused_active_lock",
            "reason": "live_pid" if pid_alive else "lock_not_stale",
            "lock_exists": True,
            "pid": pid,
            "age_s": round(age_s, 3),
            "backoff_attempts": backoff_attempts,
        }

    lock_path.unlink(missing_ok=True)
    return {
        "healed": True,
        "action": "reclaimed_stale_lock",
        "reason": "stale_dead_pid" if pid is not None else "stale_unowned_lock",
        "lock_exists": lock_path.exists(),
        "pid": pid,
        "age_s": round(age_s, 3),
        "backoff_attempts": 0,
    }
