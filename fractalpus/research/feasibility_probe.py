"""Phase 1 Real-Target Feasibility Probe & Fail-Closed Proxy Gate.

Probes local execution readiness for external benchmark/eval/harness targets
(e.g., SWE-bench, OSWorld, WebArena, Terminal-Bench, GAIA, HumanEval) and
enforces a fail-closed gate preventing Phase 1 plans from substituting a
discrete-event simulation or synthetic proxy without a tamper-evident failed
probe receipt (``FeasibilityProbeReceiptV1``).
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.octopus_ledger import record_organ_activation
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "FeasibilityProbeReceiptV1"
_VALID_PROVENANCES = frozenset({"live_execution", "dry_run", "synthetic_test"})

_EXTERNAL_TARGET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SWE-bench Verified", re.compile(r"\bswe[-_\s]?bench\s+verified\b", re.IGNORECASE)),
    ("SWE-bench Lite", re.compile(r"\bswe[-_\s]?bench\s+lite\b", re.IGNORECASE)),
    ("SWE-bench", re.compile(r"\bswe[-_\s]?bench\b", re.IGNORECASE)),
    ("VisualWebArena", re.compile(r"\bvisual\s*web\s*arena\b", re.IGNORECASE)),
    ("WebArena", re.compile(r"\bweb\s*arena\b", re.IGNORECASE)),
    ("OSWorld", re.compile(r"\bos\s*world\b", re.IGNORECASE)),
    ("Terminal-Bench", re.compile(r"\bterminal[-_\s]?bench\b", re.IGNORECASE)),
    ("TAU-bench", re.compile(r"\btau[-_\s]?bench\b", re.IGNORECASE)),
    ("BigCodeBench", re.compile(r"\bbig\s*code\s*bench\b", re.IGNORECASE)),
    ("LiveCodeBench", re.compile(r"\blive\s*code\s*bench\b", re.IGNORECASE)),
    ("HumanEval", re.compile(r"\bhuman\s*eval\b", re.IGNORECASE)),
    ("EvalPlus", re.compile(r"\beval\s*plus\b", re.IGNORECASE)),
    ("BrowseComp", re.compile(r"\bbrowse\s*comp\b", re.IGNORECASE)),
    ("ARC-AGI", re.compile(r"\barc[-_\s]?agi\b", re.IGNORECASE)),
    ("GAIA", re.compile(r"\bgaia(?:\s+(?:benchmark|eval|suite|dataset))?\b", re.IGNORECASE)),
    ("MBPP", re.compile(r"\bmbpp\b", re.IGNORECASE)),
    ("GPQA", re.compile(r"\bgpqa\b", re.IGNORECASE)),
    ("MMLU", re.compile(r"\bmmlu(?:[-_\s]?pro)?\b", re.IGNORECASE)),
    (
        "Docker-based harness",
        re.compile(r"\bdocker[-_\s]?(?:based\s+)?(?:eval|benchmark|test)?\s*harness\b", re.IGNORECASE),
    ),
    (
        "External benchmark harness",
        re.compile(
            r"\bexternal\s+(?:benchmark\s+suite|benchmark|eval\s+harness|evaluation\s+harness|harness)\b",
            re.IGNORECASE,
        ),
    ),
)

_DOCKER_INFERRED_TARGETS: frozenset[str] = frozenset(
    {
        "SWE-bench",
        "SWE-bench Verified",
        "SWE-bench Lite",
        "OSWorld",
        "WebArena",
        "VisualWebArena",
        "Terminal-Bench",
        "Docker-based harness",
    }
)

_PROXY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("discrete-event simulation", re.compile(r"\bdiscrete[-_\s]?event\s+simulat(?:ion|or)\b", re.IGNORECASE)),
    ("synthetic proxy", re.compile(r"\bsynthetic\s+prox(?:y|ies)\b", re.IGNORECASE)),
    ("mocked benchmark", re.compile(r"\bmock(?:ed)?\s+(?:benchmark|eval|evaluation|harness)\b", re.IGNORECASE)),
    ("toy substitute", re.compile(r"\btoy\s+(?:substitute|proxy|benchmark|harness|simulation)\b", re.IGNORECASE)),
    ("stubbed harness", re.compile(r"\bstub(?:bed)?\s+(?:harness|benchmark|eval|evaluator)\b", re.IGNORECASE)),
    ("fake docker harness", re.compile(r"\bfake\s+docker\s+(?:harness|container|sandbox|eval)\b", re.IGNORECASE)),
    (
        "proxy simulation",
        re.compile(
            r"\b(?:use|build|run|replace\s+with|substitute\s+with)\s+(?:a\s+|an\s+)?(?:local\s+)?(?:proxy|simulation|simulator|mock\s+harness)\b",
            re.IGNORECASE,
        ),
    ),
)

_NEGATION_WINDOW_RE = re.compile(
    r"\b(?:do\s+not|don't|never|avoid|forbid|forbids|forbidden|ban|bans|banned|reject|rejects|"
    r"without|no|not\s+use|must\s+not|shall\s+not|prohibit|prohibits|instead\s+of)\b",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(r"[\n.;!?]+|\s+[—–-]{1,2}\s+")

_REQUIRED_RECEIPT_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "target_name",
        "detected_targets",
        "real_target_feasible",
        "blocking_reasons",
        "probe_commands",
        "resources",
        "probed_utc",
        "receipt_sha256",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_external_targets(text: str) -> list[str]:
    """Return deduplicated, order-preserving canonical external target names in ``text``."""
    if not text or not text.strip():
        return []
    matches: list[tuple[int, str]] = []
    seen: set[str] = set()
    for canonical, pattern in _EXTERNAL_TARGET_PATTERNS:
        m = pattern.search(text)
        if m is None:
            continue
        # Avoid duplicating generic "SWE-bench" when a more specific variant matched at the same span.
        if canonical == "SWE-bench" and any(
            name in seen for name in ("SWE-bench Verified", "SWE-bench Lite")
        ):
            continue
        if canonical == "WebArena" and "VisualWebArena" in seen:
            continue
        if canonical not in seen:
            seen.add(canonical)
            matches.append((m.start(), canonical))
    matches.sort(key=lambda item: item[0])
    return [name for _, name in matches]


def detect_proxy_or_simulation_plan(plan_text: str) -> list[str]:
    """Detect non-negated proposals to replace a real target with a proxy or simulation."""
    if not plan_text or not plan_text.strip():
        return []
    detected: list[str] = []
    seen: set[str] = set()
    for clause in _CLAUSE_SPLIT_RE.split(plan_text):
        stripped = clause.strip()
        if not stripped:
            continue
        for label, pattern in _PROXY_PATTERNS:
            for match in pattern.finditer(stripped):
                prefix = stripped[max(0, match.start() - 60) : match.start()]
                if _NEGATION_WINDOW_RE.search(prefix):
                    continue
                if label not in seen:
                    seen.add(label)
                    detected.append(label)
    return detected


def compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of ``payload`` excluding ``receipt_sha256``."""
    canonical_body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    encoded = json.dumps(canonical_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class FeasibilityProbeReceiptV1:
    """Tamper-evident receipt for a Phase 1 real-target feasibility probe."""

    target_name: str
    detected_targets: list[str]
    real_target_feasible: bool
    blocking_reasons: list[str]
    probe_commands: list[dict[str, Any]]
    resources: dict[str, Any]
    probed_utc: str = field(default_factory=_utc_now_iso)
    schema_version: str = SCHEMA_VERSION
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = compute_receipt_sha256(self.to_dict(include_hash=False))

    def to_dict(self, *, include_hash: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "target_name": self.target_name,
            "detected_targets": list(self.detected_targets),
            "real_target_feasible": bool(self.real_target_feasible),
            "blocking_reasons": list(self.blocking_reasons),
            "probe_commands": [dict(entry) for entry in self.probe_commands],
            "resources": dict(self.resources),
            "probed_utc": self.probed_utc,
        }
        if include_hash:
            payload["receipt_sha256"] = self.receipt_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeasibilityProbeReceiptV1:
        if not isinstance(data, Mapping):
            raise TypeError("Receipt payload must be a mapping.")
        missing = _REQUIRED_RECEIPT_KEYS - set(data.keys())
        if missing:
            raise ValueError(f"Missing required receipt keys: {sorted(missing)}")
        return cls(
            schema_version=str(data["schema_version"]),
            target_name=str(data["target_name"]),
            detected_targets=[str(x) for x in data["detected_targets"]],
            real_target_feasible=bool(data["real_target_feasible"]),
            blocking_reasons=[str(x) for x in data["blocking_reasons"]],
            probe_commands=[dict(x) for x in data["probe_commands"]],
            resources=dict(data["resources"]),
            probed_utc=str(data["probed_utc"]),
            receipt_sha256=str(data["receipt_sha256"]),
        )


def verify_receipt_integrity(
    receipt: FeasibilityProbeReceiptV1 | Mapping[str, Any],
) -> tuple[bool, str]:
    """Verify schema version, required keys, and exact SHA-256 digest of a receipt."""
    payload = receipt.to_dict() if isinstance(receipt, FeasibilityProbeReceiptV1) else dict(receipt)
    missing = _REQUIRED_RECEIPT_KEYS - set(payload.keys())
    if missing:
        return False, f"missing_keys:{','.join(sorted(missing))}"
    if payload.get("schema_version") != SCHEMA_VERSION:
        return False, f"unexpected_schema_version:{payload.get('schema_version')}"
    recorded_hash = str(payload.get("receipt_sha256") or "")
    if not recorded_hash:
        return False, "missing_receipt_sha256"
    expected_hash = compute_receipt_sha256(payload)
    if recorded_hash != expected_hash:
        return False, "receipt_sha256_mismatch"
    return True, "ok"


def _run_probe_command(
    command: Sequence[str],
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    cmd = [str(part) for part in command]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            **windows_silent_subprocess_kwargs(),
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "command": cmd,
            "returncode": int(proc.returncode),
            "ok": proc.returncode == 0,
            "detail": "ok" if proc.returncode == 0 else f"exit_code_{proc.returncode}",
            "stdout_tail": (proc.stdout or "")[-400:].strip(),
            "stderr_tail": (proc.stderr or "")[-400:].strip(),
            "duration_ms": duration_ms,
        }
    except FileNotFoundError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "command": cmd,
            "returncode": 127,
            "ok": False,
            "detail": f"binary_not_found:{exc}",
            "stdout_tail": "",
            "stderr_tail": str(exc)[-400:],
            "duration_ms": duration_ms,
        }
    except subprocess.TimeoutExpired as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "command": cmd,
            "returncode": 124,
            "ok": False,
            "detail": f"timeout_after_{timeout_seconds}s",
            "stdout_tail": "",
            "stderr_tail": str(exc)[-400:],
            "duration_ms": duration_ms,
        }
    except OSError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "command": cmd,
            "returncode": 1,
            "ok": False,
            "detail": f"os_error:{exc}",
            "stdout_tail": "",
            "stderr_tail": str(exc)[-400:],
            "duration_ms": duration_ms,
        }


def _probe_ram_gb() -> tuple[float | None, float | None]:
    """Return ``(ram_total_gb, ram_available_gb)`` using psutil or OS fallback."""
    try:
        import psutil  # type: ignore[import-not-found]

        vm = psutil.virtual_memory()
        return round(vm.total / (1024**3), 2), round(vm.available / (1024**3), 2)
    except (ImportError, OSError, AttributeError):
        return _probe_ram_gb_os_fallback()


def _probe_ram_gb_os_fallback() -> tuple[float | None, float | None]:
    if sys.platform == "win32":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return (
                    round(stat.ullTotalPhys / (1024**3), 2),
                    round(stat.ullAvailPhys / (1024**3), 2),
                )
        except (OSError, AttributeError):
            return None, None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            total_kb: int | None = None
            avail_kb: int | None = None
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
            return (
                round(total_kb / (1024**2), 2) if total_kb is not None else None,
                round(avail_kb / (1024**2), 2) if avail_kb is not None else None,
            )
        except (OSError, ValueError):
            return None, None
    return None, None


def _probe_resources(
    *,
    disk_path: str | Path = ".",
    check_gpu: bool = True,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    usage = shutil.disk_usage(Path(disk_path))
    free_disk_gb = round(usage.free / (1024**3), 2)
    total_disk_gb = round(usage.total / (1024**3), 2)
    ram_total_gb, ram_available_gb = _probe_ram_gb()

    gpu_available = False
    gpu_detail = "not_checked"
    if check_gpu:
        nvidia_smi = shutil.which("nvidia-smi")
        if nvidia_smi:
            res = _run_probe_command(
                [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                timeout_seconds=timeout_seconds,
            )
            gpu_available = bool(res["ok"] and res["stdout_tail"])
            gpu_detail = res["stdout_tail"] if gpu_available else res["detail"]
        else:
            gpu_detail = "nvidia-smi not found"

    return {
        "free_disk_gb": free_disk_gb,
        "total_disk_gb": total_disk_gb,
        "ram_total_gb": ram_total_gb,
        "ram_available_gb": ram_available_gb,
        "gpu_available": gpu_available,
        "gpu_detail": gpu_detail,
    }


def run_feasibility_probe(
    target_name: str = "external_target",
    *,
    detected_targets: Sequence[str] | None = None,
    require_docker: bool | None = None,
    docker_image: str | None = None,
    required_binaries: Sequence[str] = (),
    required_packages: Sequence[str] = (),
    repo_url: str | None = None,
    require_gpu: bool = False,
    min_free_disk_gb: float = 0.0,
    min_ram_gb: float = 0.0,
    disk_path: str | Path = ".",
    probe_commands_override: Sequence[Sequence[str]] | None = None,
    timeout_seconds: float = 15.0,
) -> FeasibilityProbeReceiptV1:
    """Run local real-target feasibility checks and return a signed ``FeasibilityProbeReceiptV1``."""
    targets = list(detected_targets) if detected_targets is not None else detect_external_targets(target_name)
    if not targets and target_name:
        targets = [target_name]

    inferred_docker = any(t in _DOCKER_INFERRED_TARGETS for t in targets)
    need_docker = inferred_docker if require_docker is None else bool(require_docker)

    probe_commands: list[dict[str, Any]] = []
    blocking_reasons: list[str] = []

    resources = _probe_resources(
        disk_path=disk_path,
        check_gpu=require_gpu or probe_commands_override is None,
        timeout_seconds=min(timeout_seconds, 10.0),
    )

    if min_free_disk_gb > 0 and resources["free_disk_gb"] < min_free_disk_gb:
        blocking_reasons.append(
            f"insufficient_disk_space:{resources['free_disk_gb']}GB<{min_free_disk_gb}GB"
        )
    if min_ram_gb > 0:
        avail = resources.get("ram_available_gb")
        if avail is None or avail < min_ram_gb:
            blocking_reasons.append(f"insufficient_ram:{avail}GB<{min_ram_gb}GB")
    if require_gpu and not resources.get("gpu_available"):
        blocking_reasons.append(f"gpu_unavailable:{resources.get('gpu_detail')}")

    if probe_commands_override is not None:
        for cmd in probe_commands_override:
            result = _run_probe_command(cmd, timeout_seconds=timeout_seconds)
            probe_commands.append(result)
            if not result["ok"]:
                blocking_reasons.append(
                    f"probe_command_failed:{' '.join(result['command'])}:{result['detail']}"
                )
    else:
        if need_docker:
            docker_bin = shutil.which("docker")
            if not docker_bin:
                probe_commands.append(
                    {
                        "command": ["docker", "info"],
                        "returncode": 127,
                        "ok": False,
                        "detail": "docker_cli_not_found",
                        "stdout_tail": "",
                        "stderr_tail": "docker not found on PATH",
                        "duration_ms": 0,
                    }
                )
                blocking_reasons.append("docker_cli_not_found")
            else:
                docker_res = _run_probe_command([docker_bin, "info"], timeout_seconds=timeout_seconds)
                probe_commands.append(docker_res)
                if not docker_res["ok"]:
                    blocking_reasons.append(f"docker_daemon_unavailable:{docker_res['detail']}")
                elif docker_image:
                    img_res = _run_probe_command(
                        [docker_bin, "image", "inspect", docker_image],
                        timeout_seconds=timeout_seconds,
                    )
                    probe_commands.append(img_res)
                    if not img_res["ok"]:
                        blocking_reasons.append(f"docker_image_missing:{docker_image}")

        for binary in required_binaries:
            resolved = shutil.which(binary)
            if not resolved:
                probe_commands.append(
                    {
                        "command": [binary, "--version"],
                        "returncode": 127,
                        "ok": False,
                        "detail": f"binary_not_found:{binary}",
                        "stdout_tail": "",
                        "stderr_tail": f"{binary} not found on PATH",
                        "duration_ms": 0,
                    }
                )
                blocking_reasons.append(f"required_binary_missing:{binary}")
            else:
                bin_res = _run_probe_command([resolved, "--version"], timeout_seconds=timeout_seconds)
                probe_commands.append(bin_res)
                if not bin_res["ok"]:
                    blocking_reasons.append(f"required_binary_failed:{binary}:{bin_res['detail']}")

        for pkg in required_packages:
            found = importlib.util.find_spec(pkg) is not None
            probe_commands.append(
                {
                    "command": ["python", "-c", f"import importlib.util; assert importlib.util.find_spec({pkg!r})"],
                    "returncode": 0 if found else 1,
                    "ok": found,
                    "detail": "ok" if found else f"package_not_found:{pkg}",
                    "stdout_tail": pkg if found else "",
                    "stderr_tail": "" if found else f"No module named {pkg!r}",
                    "duration_ms": 0,
                }
            )
            if not found:
                blocking_reasons.append(f"required_package_missing:{pkg}")

        if repo_url:
            git_bin = shutil.which("git") or "git"
            git_res = _run_probe_command(
                [git_bin, "ls-remote", "--exit-code", repo_url, "HEAD"],
                timeout_seconds=timeout_seconds,
            )
            probe_commands.append(git_res)
            if not git_res["ok"]:
                blocking_reasons.append(f"repo_unreachable:{repo_url}:{git_res['detail']}")

        if not probe_commands:
            probe_commands.append(
                _run_probe_command([sys.executable, "--version"], timeout_seconds=timeout_seconds)
            )
            if not probe_commands[-1]["ok"]:
                blocking_reasons.append(f"python_probe_failed:{probe_commands[-1]['detail']}")

    return FeasibilityProbeReceiptV1(
        target_name=target_name,
        detected_targets=targets,
        real_target_feasible=len(blocking_reasons) == 0,
        blocking_reasons=blocking_reasons,
        probe_commands=probe_commands,
        resources=resources,
    )


@dataclass
class Phase1ProxyGateDecision:
    """Result of evaluating the Phase 1 fail-closed real-target proxy gate."""

    approved: bool
    reason: str
    detected_targets: list[str]
    proxy_signals: list[str]
    receipt_verified: bool = False
    receipt_sha256: str | None = None
    blocking_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": bool(self.approved),
            "reason": self.reason,
            "detected_targets": list(self.detected_targets),
            "proxy_signals": list(self.proxy_signals),
            "receipt_verified": bool(self.receipt_verified),
            "receipt_sha256": self.receipt_sha256,
            "blocking_reasons": list(self.blocking_reasons),
        }


def _load_receipt(
    receipt: FeasibilityProbeReceiptV1 | Mapping[str, Any] | str | Path | None,
) -> tuple[FeasibilityProbeReceiptV1 | None, str | None]:
    if receipt is None:
        return None, "missing"
    if isinstance(receipt, FeasibilityProbeReceiptV1):
        return receipt, None
    if isinstance(receipt, (str, Path)):
        path = Path(receipt)
        if not path.is_file():
            return None, "missing"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, "unreadable"
        if not isinstance(raw, Mapping):
            return None, "invalid"
        try:
            return FeasibilityProbeReceiptV1.from_dict(raw), None
        except (ValueError, TypeError):
            return None, "invalid"
    if isinstance(receipt, Mapping):
        try:
            return FeasibilityProbeReceiptV1.from_dict(receipt), None
        except (ValueError, TypeError):
            return None, "invalid"
    return None, "invalid"


def _record_gate_activation(
    decision: Phase1ProxyGateDecision,
    *,
    provenance: str,
) -> None:
    eff_provenance = provenance if provenance in _VALID_PROVENANCES else "live_execution"
    record_organ_activation(
        "phase1_feasibility_probe_gate",
        phase="phase1_proxy_gate",
        invoked=True,
        effective=not decision.approved or decision.receipt_verified,
        provenance=eff_provenance,
        detail={
            "approved": decision.approved,
            "reason": decision.reason,
            "detected_targets_count": len(decision.detected_targets),
            "proxy_signals_count": len(decision.proxy_signals),
            "receipt_verified": decision.receipt_verified,
        },
    )


def evaluate_phase1_proxy_gate(
    mission_brief: str,
    plan_text: str,
    receipt: FeasibilityProbeReceiptV1 | Mapping[str, Any] | str | Path | None = None,
    *,
    provenance: str = "live_execution",
) -> Phase1ProxyGateDecision:
    """Fail-closed Phase 1 gate blocking proxy/simulation substitution without verified blocker."""
    detected_targets = detect_external_targets(f"{mission_brief}\n{plan_text}")
    proxy_signals = detect_proxy_or_simulation_plan(plan_text)

    if not detected_targets:
        decision = Phase1ProxyGateDecision(
            approved=True,
            reason="no_external_target_detected",
            detected_targets=[],
            proxy_signals=proxy_signals,
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    if not proxy_signals:
        decision = Phase1ProxyGateDecision(
            approved=True,
            reason="real_target_execution_approved",
            detected_targets=detected_targets,
            proxy_signals=[],
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    loaded_receipt, load_error = _load_receipt(receipt)
    if load_error == "missing" or loaded_receipt is None and load_error is None:
        decision = Phase1ProxyGateDecision(
            approved=False,
            reason="missing_feasibility_probe_receipt",
            detected_targets=detected_targets,
            proxy_signals=proxy_signals,
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    if load_error is not None or loaded_receipt is None:
        decision = Phase1ProxyGateDecision(
            approved=False,
            reason="invalid_or_tampered_feasibility_probe_receipt",
            detected_targets=detected_targets,
            proxy_signals=proxy_signals,
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    integrity_ok, _integrity_detail = verify_receipt_integrity(loaded_receipt)
    if not integrity_ok:
        decision = Phase1ProxyGateDecision(
            approved=False,
            reason="invalid_or_tampered_feasibility_probe_receipt",
            detected_targets=detected_targets,
            proxy_signals=proxy_signals,
            receipt_verified=False,
            receipt_sha256=loaded_receipt.receipt_sha256,
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    if loaded_receipt.real_target_feasible:
        decision = Phase1ProxyGateDecision(
            approved=False,
            reason="real_target_is_feasible_proxy_forbidden",
            detected_targets=detected_targets,
            proxy_signals=proxy_signals,
            receipt_verified=True,
            receipt_sha256=loaded_receipt.receipt_sha256,
            blocking_reasons=list(loaded_receipt.blocking_reasons),
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    if not loaded_receipt.blocking_reasons or not loaded_receipt.probe_commands:
        decision = Phase1ProxyGateDecision(
            approved=False,
            reason="incomplete_failed_probe_receipt",
            detected_targets=detected_targets,
            proxy_signals=proxy_signals,
            receipt_verified=True,
            receipt_sha256=loaded_receipt.receipt_sha256,
            blocking_reasons=list(loaded_receipt.blocking_reasons),
        )
        _record_gate_activation(decision, provenance=provenance)
        return decision

    decision = Phase1ProxyGateDecision(
        approved=True,
        reason="proxy_fallback_approved_with_verified_blocker",
        detected_targets=detected_targets,
        proxy_signals=proxy_signals,
        receipt_verified=True,
        receipt_sha256=loaded_receipt.receipt_sha256,
        blocking_reasons=list(loaded_receipt.blocking_reasons),
    )
    _record_gate_activation(decision, provenance=provenance)
    return decision


def _read_text_arg(inline: str | None, file_path: str | None) -> str:
    parts: list[str] = []
    if inline:
        parts.append(inline)
    if file_path:
        parts.append(Path(file_path).read_text(encoding="utf-8"))
    return "\n".join(parts)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.research.feasibility_probe",
        description="Phase 1 Real-Target Feasibility Probe & Fail-Closed Proxy Gate.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    probe_p = subparsers.add_parser("probe", help="Run local feasibility probe and emit FeasibilityProbeReceiptV1 JSON.")
    probe_p.add_argument("--target", default="external_target", help="Target benchmark/harness name.")
    probe_p.add_argument("--docker-image", default=None, help="Optional Docker image to inspect.")
    probe_p.add_argument("--require-docker", action="store_true", default=None, help="Require Docker daemon.")
    probe_p.add_argument("--no-docker", action="store_true", help="Disable inferred Docker requirement.")
    probe_p.add_argument("--binary", action="append", default=[], help="Required binary on PATH (repeatable).")
    probe_p.add_argument("--package", action="append", default=[], help="Required Python package (repeatable).")
    probe_p.add_argument("--repo-url", default=None, help="Optional upstream git repo URL to probe.")
    probe_p.add_argument("--require-gpu", action="store_true", help="Require an NVIDIA GPU via nvidia-smi.")
    probe_p.add_argument("--min-free-disk-gb", type=float, default=0.0, help="Minimum required free disk GB.")
    probe_p.add_argument("--min-ram-gb", type=float, default=0.0, help="Minimum required available RAM GB.")
    probe_p.add_argument("--out", default=None, help="Optional output path for receipt JSON.")

    gate_p = subparsers.add_parser("gate", help="Evaluate Phase 1 fail-closed proxy gate.")
    gate_p.add_argument("--brief", default=None, help="Inline mission brief text.")
    gate_p.add_argument("--brief-file", default=None, help="Path to mission brief file.")
    gate_p.add_argument("--plan", default=None, help="Inline Phase 1 plan text.")
    gate_p.add_argument("--plan-file", default=None, help="Path to Phase 1 plan file.")
    gate_p.add_argument("--receipt", default=None, help="Path to FeasibilityProbeReceiptV1 JSON.")
    gate_p.add_argument("--auto-probe", action="store_true", help="Run local probe automatically if no receipt provided.")
    gate_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "probe":
        require_docker: bool | None = False if args.no_docker else args.require_docker
        receipt = run_feasibility_probe(
            target_name=args.target,
            require_docker=require_docker,
            docker_image=args.docker_image,
            required_binaries=args.binary,
            required_packages=args.package,
            repo_url=args.repo_url,
            require_gpu=args.require_gpu,
            min_free_disk_gb=args.min_free_disk_gb,
            min_ram_gb=args.min_ram_gb,
        )
        rendered = json.dumps(receipt.to_dict(), indent=2, sort_keys=True)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    brief = _read_text_arg(args.brief, args.brief_file)
    plan = _read_text_arg(args.plan, args.plan_file)
    receipt_input: FeasibilityProbeReceiptV1 | str | None = args.receipt
    if receipt_input is None and args.auto_probe:
        targets = detect_external_targets(f"{brief}\n{plan}")
        if targets:
            receipt_input = run_feasibility_probe(target_name=targets[0], detected_targets=targets)

    decision = evaluate_phase1_proxy_gate(
        mission_brief=brief,
        plan_text=plan,
        receipt=receipt_input,
        provenance="live_execution",
    )
    if args.as_json:
        print(json.dumps(decision.to_dict(), indent=2, sort_keys=True))
    else:
        status = "APPROVED" if decision.approved else "REJECTED"
        print(f"[{status}] reason={decision.reason} targets={decision.detected_targets}")
    return 0 if decision.approved else 2


__all__ = [
    "SCHEMA_VERSION",
    "FeasibilityProbeReceiptV1",
    "Phase1ProxyGateDecision",
    "compute_receipt_sha256",
    "detect_external_targets",
    "detect_proxy_or_simulation_plan",
    "evaluate_phase1_proxy_gate",
    "main",
    "run_feasibility_probe",
    "verify_receipt_integrity",
]


if __name__ == "__main__":
    raise SystemExit(main())
