"""Objective Behavioral Verification Tournament Engine.

Evaluates speculative candidate arms using:
1. Hard System-0 gates FIRST (status == "completed", real pytest, real ruff check,
   and secret/local-path airlock hygiene check).
2. Objective Behavioral + Taste-Driven Development (simplicity/churn) + Latency scoring.
3. Cross-family adversarial ``a_1 -> a_2`` judge (pluggable callable or OpenRouter
   DeepSeek V4.1-1214 with zero token/reasoning/spend caps and graceful offline fallback).
4. HMAC-SHA256 signed ``TournamentReceiptV1`` receipt.

Pure Python 3.10+ stdlib + ``fractalpus.intel.openrouter_client``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_TOURNAMENT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
DEFAULT_TOURNAMENT_HMAC_KEY = b"fractalpus-tournament-receipt-v1"
TOURNAMENT_HMAC_ENV_VAR = "FRACTALPUS_TOURNAMENT_HMAC_KEY"
TOURNAMENT_RECEIPT_SCHEMA_VERSION = "tournament_receipt.v1"

_SNIPPET_MAX_CHARS = 2000
_SUBPROCESS_TIMEOUT_SECONDS = 300.0

_IGNORED_HOME_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "yourname",
        "<user>",
        "runner",
        "runneradmin",
        "alice",
        "bob",
        "example",
        "test",
    }
)

_FORBIDDEN_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "secrets.json",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
)

_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")),
    ("github_pat_classic", re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")),
    ("github_pat_fine", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}\b")),
    ("google_api_key", re.compile(r"\bAIza(?:Sy)?[0-9A-Za-z_\-]{16,}\b")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    (
        "env_secret_assignment",
        re.compile(
            r"(?im)^\+?\s*[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*"
            r"(?!\s*(?:$|\#|\"\"|''|<|\$\{|os\.environ|getenv|None|True|False|\[REDACTED))([^\s#]+)"
        ),
    ),
)

_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b[A-Za-z]:\\{1,2}Users\\{1,2}([^\\\s\"',;:\)]+)"),
    re.compile(r"(?i)\b[A-Za-z]:/Users/([^/\s\"',;:\)]+)"),
    re.compile(r"(?<![A-Za-z0-9_])/Users/([^/\s\"',;:\)]+)"),
    re.compile(r"(?<![A-Za-z0-9_])/home/([^/\s\"',;:\)]+)"),
)


def _get_field(candidate: Any, key: str, default: Any = None) -> Any:
    """Duck-typed field accessor supporting both dicts/mappings and objects/dataclasses."""
    if isinstance(candidate, Mapping):
        return candidate.get(key, default)
    return getattr(candidate, key, default)


def _truncate_text(text: str, max_chars: int = _SNIPPET_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"... [truncated {len(text) - max_chars} chars]"


def _redact_match(rule: str, match: re.Match[str]) -> str:
    text = match.group(0)
    if rule == "env_secret_assignment":
        eq_idx = text.find("=")
        if eq_idx != -1:
            return f"{text[:eq_idx + 1]}[REDACTED]"
    if rule == "bearer_token":
        return "Bearer [REDACTED]"
    return f"[REDACTED:{rule}]"


def _iter_scannable_diff_lines(diff_patch: str) -> list[tuple[int, str]]:
    """Return (1-based line number, line) skipping diff headers and deleted lines."""
    result: list[tuple[int, str]] = []
    for idx, line in enumerate(diff_patch.splitlines(), start=1):
        if line.startswith(("--- ", "+++ ", "@@ ")):
            continue
        if line.startswith("-") and not line.startswith("-----"):
            continue
        result.append((idx, line))
    return result


def _is_forbidden_file_path(file_path: str) -> str | None:
    normalized = file_path.replace("\\", "/").strip()
    if not normalized:
        return None
    basename = normalized.rsplit("/", 1)[-1]
    lower_base = basename.lower()
    for pattern in _FORBIDDEN_FILE_PATTERNS:
        if fnmatch.fnmatch(lower_base, pattern.lower()):
            return pattern
    return None


def check_airlock(
    diff_patch: str,
    files_changed: Sequence[str] = (),
) -> dict[str, Any]:
    """Scan diff content and changed file paths for secrets and machine-local paths.

    Returns ``{"passed": bool, "violations": list[dict[str, str]]}`` with redacted
    snippets so raw secrets are never echoed into receipts or logs.
    """
    violations: list[dict[str, str]] = []

    for raw_path in files_changed or ():
        path_str = str(raw_path)
        matched_pattern = _is_forbidden_file_path(path_str)
        if matched_pattern is not None:
            violations.append(
                {
                    "kind": "forbidden_file",
                    "rule": matched_pattern,
                    "location": path_str,
                    "snippet": "[REDACTED_FILE_PATH]",
                }
            )

    if diff_patch:
        for line_no, line in _iter_scannable_diff_lines(diff_patch):
            for rule_name, pattern in _SECRET_RULES:
                match = pattern.search(line)
                if match is not None:
                    violations.append(
                        {
                            "kind": "secret",
                            "rule": rule_name,
                            "location": f"diff:L{line_no}",
                            "snippet": _redact_match(rule_name, match),
                        }
                    )
            for pattern in _HOME_PATH_PATTERNS:
                for match in pattern.finditer(line):
                    username = match.group(1).strip().strip("`'\"").lower()
                    if username in _IGNORED_HOME_USERS:
                        continue
                    violations.append(
                        {
                            "kind": "local_user_path",
                            "rule": "machine_local_home_path",
                            "location": f"diff:L{line_no}",
                            "snippet": "<USER_HOME_REDACTED>",
                        }
                    )

    return {
        "passed": len(violations) == 0,
        "violations": violations,
    }


def _coerce_finite_float(value: Any) -> float | None:
    """Parse a finite float, returning None for bools, NaN, Inf, or malformed values."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _coerce_optional_int(value: Any) -> int | None:
    """Parse an integer safely, returning None for bools, non-finite floats, or bad strings."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _estimate_diff_stats(
    diff_patch: str,
    insertions: int,
    deletions: int,
    net_loc_delta: int | None,
) -> tuple[int, int, int]:
    """Estimate (insertions, deletions, net_loc_delta) from diff_patch when counts are zero."""
    ins = max(0, int(insertions or 0))
    dels = max(0, int(deletions or 0))
    if ins == 0 and dels == 0 and diff_patch:
        for line in diff_patch.splitlines():
            if line.startswith(("+++", "---")):
                continue
            if line.startswith("+"):
                ins += 1
            elif line.startswith("-"):
                dels += 1
    if net_loc_delta is None:
        net = ins - dels
    else:
        net = int(net_loc_delta)
        if net == 0 and (ins != dels):
            net = ins - dels
    return ins, dels, net


def _run_pytest_gate(
    worktree_path: Path,
    test_targets: Sequence[str],
) -> dict[str, Any]:
    cmd = [sys.executable, "-m", "pytest", *[str(t) for t in test_targets], "-q"]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        summary_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        summary = summary_lines[-1] if summary_lines else ""
        return {
            "passed": proc.returncode == 0,
            "skipped": False,
            "exit_code": int(proc.returncode),
            "command": cmd,
            "summary": _truncate_text(summary, 500),
            "duration_ms": duration_ms,
            "stdout_snippet": _truncate_text(stdout),
            "stderr_snippet": _truncate_text(stderr),
        }
    except subprocess.TimeoutExpired:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "passed": False,
            "skipped": False,
            "exit_code": -1,
            "command": cmd,
            "summary": "pytest_timeout",
            "duration_ms": duration_ms,
            "stdout_snippet": "",
            "stderr_snippet": f"Timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s",
        }
    except OSError as exc:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "passed": False,
            "skipped": False,
            "exit_code": -1,
            "command": cmd,
            "summary": f"pytest_exec_error: {exc}",
            "duration_ms": duration_ms,
            "stdout_snippet": "",
            "stderr_snippet": _truncate_text(str(exc)),
        }


def _run_ruff_gate(
    worktree_path: Path,
    files_changed: Sequence[str],
) -> dict[str, Any]:
    existing_py_files: list[str] = []
    seen: set[str] = set()
    for raw_file in files_changed or ():
        rel = str(raw_file).strip()
        if not rel or not rel.lower().endswith(".py"):
            continue
        candidate_path = Path(rel)
        full_path = candidate_path if candidate_path.is_absolute() else (worktree_path / candidate_path)
        if full_path.is_file():
            norm = str(rel)
            if norm not in seen:
                seen.add(norm)
                existing_py_files.append(norm)

    if not existing_py_files:
        return {
            "passed": True,
            "skipped": True,
            "exit_code": 0,
            "violations": [],
            "duration_ms": 0.0,
        }

    cmd_candidates: list[list[str]] = [[sys.executable, "-m", "ruff", "check", *existing_py_files]]
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        cmd_candidates.append([ruff_bin, "check", *existing_py_files])

    t0 = time.perf_counter()
    last_result: dict[str, Any] | None = None
    for cmd in cmd_candidates:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_SECONDS,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            # If python -m ruff is missing, try direct ruff binary fallback if available.
            if (
                proc.returncode != 0
                and "No module named ruff" in combined
                and len(cmd_candidates) > 1
                and cmd is cmd_candidates[0]
            ):
                continue
            violations = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
            return {
                "passed": proc.returncode == 0,
                "skipped": False,
                "exit_code": int(proc.returncode),
                "command": cmd,
                "violations": violations[:100],
                "duration_ms": duration_ms,
                "stderr_snippet": _truncate_text(proc.stderr or ""),
            }
        except subprocess.TimeoutExpired:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            last_result = {
                "passed": False,
                "skipped": False,
                "exit_code": -1,
                "command": cmd,
                "violations": ["ruff_timeout"],
                "duration_ms": duration_ms,
                "stderr_snippet": f"Timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s",
            }
        except OSError as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            last_result = {
                "passed": False,
                "skipped": False,
                "exit_code": -1,
                "command": cmd,
                "violations": [f"ruff_exec_error: {exc}"],
                "duration_ms": duration_ms,
                "stderr_snippet": _truncate_text(str(exc)),
            }

    return last_result or {
        "passed": False,
        "skipped": False,
        "exit_code": -1,
        "violations": ["ruff_unavailable"],
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def _resolve_hmac_key(key: bytes | str | None = None) -> bytes:
    if key is not None:
        return key.encode("utf-8") if isinstance(key, str) else bytes(key)
    env_key = os.environ.get(TOURNAMENT_HMAC_ENV_VAR, "").strip()
    if env_key:
        return env_key.encode("utf-8")
    return DEFAULT_TOURNAMENT_HMAC_KEY


def _has_non_finite_float(obj: Any) -> bool:
    """Return True if any float anywhere inside obj is NaN or Inf."""
    if isinstance(obj, bool):
        return False
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, Mapping):
        return any(_has_non_finite_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_non_finite_float(item) for item in obj)
    return False


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    filtered = {k: v for k, v in payload.items() if k != "hmac_sha256"}
    return json.dumps(
        filtered,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def sign_receipt_hmac(
    payload: Mapping[str, Any],
    key: bytes | str | None = None,
) -> str:
    """Compute canonical HMAC-SHA256 hex digest over payload excluding ``hmac_sha256``."""
    secret = _resolve_hmac_key(key)
    canonical = _canonical_json_bytes(payload)
    return hmac.new(secret, canonical, hashlib.sha256).hexdigest()


@dataclass
class TournamentReceiptV1:
    """HMAC-SHA256 signed receipt for a speculative tournament evaluation."""

    schema_version: str = TOURNAMENT_RECEIPT_SCHEMA_VERSION
    tournament_id: str = ""
    timestamp_utc: str = ""
    winner_arm_id: str | None = None
    eliminated_arms: list[dict[str, Any]] = field(default_factory=list)
    rankings: list[dict[str, Any]] = field(default_factory=list)
    s0_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    adversarial_critique: dict[str, Any] | None = None
    openrouter_model: str | None = None
    jev_call_id: str | None = None
    hmac_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_receipt_hmac(
    receipt: TournamentReceiptV1 | Mapping[str, Any],
    key: bytes | str | None = None,
) -> bool:
    """Verify receipt HMAC-SHA256 signature using constant-time compare. Fails closed."""
    if isinstance(receipt, TournamentReceiptV1):
        data: Mapping[str, Any] = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = receipt
    else:
        return False

    signature = data.get("hmac_sha256")
    if not isinstance(signature, str) or not signature.strip():
        return False

    try:
        expected = sign_receipt_hmac(data, key=key)
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(signature.strip().lower(), expected.lower())


def _summarize_candidate_for_judge(entry: Mapping[str, Any]) -> dict[str, Any]:
    diff_patch = str(entry.get("diff_patch") or "")
    return {
        "arm_id": entry["arm_id"],
        "model_family": entry["model_family"],
        "branch_name": entry["branch_name"],
        "files_changed": entry["files_changed"],
        "insertions": entry["insertions"],
        "deletions": entry["deletions"],
        "net_loc_delta": entry["net_loc_delta"],
        "latency_ms": entry["latency_ms"],
        "behavioral_score": entry["behavioral_score"],
        "simplicity_score": entry["simplicity_score"],
        "latency_score": entry["latency_score"],
        "composite_score": entry["composite_score"],
        "diff_snippet": _truncate_text(diff_patch, 4000),
    }


def _run_openrouter_adversarial_judge(
    s0_passing: list[dict[str, Any]],
    s0_receipts: dict[str, dict[str, Any]],
) -> tuple[str | None, dict[str, Any], str | None]:
    """Run two-pass cross-family adversarial critique (a_1 -> a_2) via OpenRouter."""
    valid_arm_ids = {str(entry["arm_id"]) for entry in s0_passing}
    summaries = [_summarize_candidate_for_judge(entry) for entry in s0_passing]
    passing_receipts = {arm_id: s0_receipts.get(arm_id, {}) for arm_id in valid_arm_ids}
    context_json = json.dumps(
        {"candidates": summaries, "s0_receipts": passing_receipts},
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
    )

    client = OpenRouterClient(
        default_model=DEFAULT_TOURNAMENT_OPENROUTER_MODEL,
        auto_provider_routing=True,
        daily_budget_usd=None,
        fail_open=True,
    )

    a1_prompt = (
        "You are Judge Pass a_1 (proposer) in an objective code tournament.\n"
        "All candidates below have ALREADY passed System-0 verification gates.\n"
        "Propose the strongest winner, steelman its correctness and simplicity/taste, "
        "and identify concrete edge-case risks for every candidate.\n\n"
        f"DATA:\n{context_json}"
    )
    a1_res = client.ask_text(a1_prompt, max_tokens=None)
    if not a1_res.ok or not a1_res.text.strip():
        return (
            None,
            {
                "status": "OFFLINE_FALLBACK",
                "stage": "a_1",
                "reason": a1_res.error or "empty_a1_response",
            },
            a1_res.model or DEFAULT_TOURNAMENT_OPENROUTER_MODEL,
        )

    a2_prompt = (
        "You are Judge Pass a_2 (hostile adversarial reviewer) in a code tournament.\n"
        "Critique Pass a_1 ruthlessly for hidden bugs, unnecessary complexity, bloat, "
        "or weak assumptions. Then select the final winner among the S0-passing candidates.\n"
        "Respond strictly with a JSON object matching:\n"
        '{"winner_arm_id": "<valid_arm_id>", "confidence": 0.0, '
        '"rationale": "...", "runner_up_insights": {"<arm_id>": "..."}}\n\n'
        f"VALID_ARM_IDS: {sorted(valid_arm_ids)}\n\n"
        f"PASS_A1:\n{a1_res.text}\n\n"
        f"DATA:\n{context_json}"
    )
    a2_res = client.ask_json(a2_prompt, max_tokens=None)
    if not a2_res.ok or not isinstance(a2_res.parsed_json, dict):
        return (
            None,
            {
                "status": "OFFLINE_FALLBACK",
                "stage": "a_2",
                "reason": a2_res.error or "invalid_a2_json",
                "a_1_proposal": _truncate_text(a1_res.text, 2000),
            },
            a2_res.model or a1_res.model or DEFAULT_TOURNAMENT_OPENROUTER_MODEL,
        )

    verdict = dict(a2_res.parsed_json)
    winner_arm_id = verdict.get("winner_arm_id")
    if not isinstance(winner_arm_id, str) or winner_arm_id not in valid_arm_ids:
        return (
            None,
            {
                "status": "OFFLINE_FALLBACK",
                "stage": "a_2_validation",
                "reason": f"invalid_winner_arm_id: {winner_arm_id!r}",
                "a_1_proposal": _truncate_text(a1_res.text, 2000),
                "raw_verdict": verdict,
            },
            a2_res.model or a1_res.model or DEFAULT_TOURNAMENT_OPENROUTER_MODEL,
        )

    raw_confidence = _coerce_finite_float(verdict.get("confidence", 0.0))
    critique: dict[str, Any] = {
        "status": "COMPLETED",
        "mode": "openrouter_a1_a2",
        "a_1_proposal": _truncate_text(a1_res.text, 4000),
        "winner_arm_id": winner_arm_id,
        "confidence": raw_confidence if raw_confidence is not None else 0.0,
        "rationale": str(verdict.get("rationale") or ""),
        "runner_up_insights": (
            dict(verdict["runner_up_insights"])
            if isinstance(verdict.get("runner_up_insights"), dict)
            else {}
        ),
    }
    return winner_arm_id, critique, a2_res.model or a1_res.model or DEFAULT_TOURNAMENT_OPENROUTER_MODEL


def judge_candidates(
    candidates: Sequence[Any],
    *,
    test_targets: Sequence[str] = (),
    run_pytest: bool = True,
    run_ruff: bool = True,
    run_airlock: bool = True,
    enable_adversarial_judge: bool = True,
    adversarial_judge_fn: Callable[..., Mapping[str, Any]] | None = None,
    codex_judge_fn: Callable[..., Mapping[str, Any]] | None = None,
    jev_call_id: str | None = None,
    hmac_key: bytes | str | None = None,
    tournament_id: str | None = None,
) -> TournamentReceiptV1:
    """Evaluate speculative candidates through S0 gates, scoring, and adversarial judging."""
    resolved_tournament_id = tournament_id or f"tour-{uuid.uuid4().hex[:12]}"
    timestamp_utc = datetime.now(timezone.utc).isoformat()

    eliminated_arms: list[dict[str, Any]] = []
    s0_passing: list[dict[str, Any]] = []
    s0_receipts: dict[str, dict[str, Any]] = {}

    for idx, candidate in enumerate(candidates):
        arm_id = str(_get_field(candidate, "arm_id", f"arm-{idx}"))
        model_family = str(_get_field(candidate, "model_family", "unknown"))
        branch_name = str(_get_field(candidate, "branch_name", ""))
        raw_worktree = _get_field(candidate, "worktree_path", None)
        status = str(_get_field(candidate, "status", ""))
        diff_patch = str(_get_field(candidate, "diff_patch", "") or "")
        files_changed_raw = _get_field(candidate, "files_changed", ()) or ()
        files_changed = [str(f) for f in files_changed_raw]
        raw_ins_val = _get_field(candidate, "insertions", 0)
        raw_dels_val = _get_field(candidate, "deletions", 0)
        raw_net_val = _get_field(candidate, "net_loc_delta", None)
        raw_latency_val = _get_field(candidate, "latency_ms", 0.0)
        error = _get_field(candidate, "error", None)
        metadata = _get_field(candidate, "metadata", None)

        raw_ins = _coerce_optional_int(raw_ins_val)
        raw_dels = _coerce_optional_int(raw_dels_val)
        raw_net = None if raw_net_val is None else _coerce_optional_int(raw_net_val)
        latency_ms = _coerce_finite_float(raw_latency_val)

        arm_s0: dict[str, Any] = {
            "arm_id": arm_id,
            "status": status,
            "pytest": None,
            "ruff": None,
            "airlock": None,
        }
        s0_receipts[arm_id] = arm_s0

        if status != "completed":
            reason = f"status_not_completed: {status}"
            arm_s0["s0_passed"] = False
            arm_s0["eliminated_reason"] = reason
            eliminated_arms.append(
                {
                    "arm_id": arm_id,
                    "model_family": model_family,
                    "branch_name": branch_name,
                    "status": status,
                    "s0_passed": False,
                    "eliminated_reason": reason,
                    "error": str(error) if error is not None else None,
                    "behavioral_score": 0.0,
                    "simplicity_score": 0.0,
                    "latency_score": 0.0,
                    "composite_score": 0.0,
                }
            )
            continue

        malformed_reasons: list[str] = []
        if latency_ms is None:
            malformed_reasons.append(f"malformed_latency_ms: {raw_latency_val!r}")
        elif latency_ms < 0.0:
            malformed_reasons.append(f"negative_latency_ms: {latency_ms}")
        if (
            raw_ins is None
            or raw_dels is None
            or raw_ins < 0
            or raw_dels < 0
            or (raw_net_val is not None and raw_net is None)
        ):
            malformed_reasons.append("malformed_diff_stats")

        if malformed_reasons:
            reason = "; ".join(malformed_reasons)
            arm_s0["s0_passed"] = False
            arm_s0["eliminated_reason"] = reason
            eliminated_arms.append(
                {
                    "arm_id": arm_id,
                    "model_family": model_family,
                    "branch_name": branch_name,
                    "status": status,
                    "s0_passed": False,
                    "eliminated_reason": reason,
                    "error": str(error) if error is not None else None,
                    "behavioral_score": 0.0,
                    "simplicity_score": 0.0,
                    "latency_score": 0.0,
                    "composite_score": 0.0,
                }
            )
            continue

        insertions, deletions, net_loc_delta = _estimate_diff_stats(
            diff_patch, raw_ins, raw_dels, raw_net
        )

        elimination_reasons: list[str] = []
        worktree_dir: Path | None = None
        if raw_worktree:
            candidate_dir = Path(str(raw_worktree))
            if candidate_dir.is_dir():
                worktree_dir = candidate_dir

        if run_pytest and worktree_dir is not None:
            pytest_res = _run_pytest_gate(worktree_dir, test_targets)
            arm_s0["pytest"] = pytest_res
            if not pytest_res.get("passed", False):
                elimination_reasons.append(
                    f"pytest_failed: exit_code={pytest_res.get('exit_code')}"
                )

        if run_ruff and worktree_dir is not None:
            ruff_res = _run_ruff_gate(worktree_dir, files_changed)
            arm_s0["ruff"] = ruff_res
            if not ruff_res.get("passed", False):
                elimination_reasons.append(
                    f"ruff_failed: exit_code={ruff_res.get('exit_code')}"
                )

        if run_airlock:
            airlock_res = check_airlock(diff_patch, files_changed=files_changed)
            arm_s0["airlock"] = airlock_res
            if not airlock_res.get("passed", False):
                kinds = sorted({v.get("kind", "unknown") for v in airlock_res.get("violations", [])})
                elimination_reasons.append(f"airlock_failed: {','.join(kinds)}")

        if elimination_reasons:
            reason = "; ".join(elimination_reasons)
            arm_s0["s0_passed"] = False
            arm_s0["eliminated_reason"] = reason
            eliminated_arms.append(
                {
                    "arm_id": arm_id,
                    "model_family": model_family,
                    "branch_name": branch_name,
                    "status": status,
                    "s0_passed": False,
                    "eliminated_reason": reason,
                    "error": str(error) if error is not None else None,
                    "behavioral_score": 0.0,
                    "simplicity_score": 0.0,
                    "latency_score": 0.0,
                    "composite_score": 0.0,
                }
            )
            continue

        arm_s0["s0_passed"] = True
        behavioral_score = 1.0
        churn = max(0, insertions) + max(0, deletions)
        simplicity_score = round(
            0.6 * (1.0 / (1.0 + churn / 50.0))
            + 0.4 * (1.0 / (1.0 + abs(net_loc_delta) / 25.0)),
            6,
        )
        latency_score = round(1.0 / (1.0 + max(0.0, latency_ms) / 30000.0), 6)
        composite_score = round(
            0.50 * behavioral_score + 0.40 * simplicity_score + 0.10 * latency_score,
            6,
        )
        if not all(
            math.isfinite(s)
            for s in (behavioral_score, simplicity_score, latency_score, composite_score)
        ):
            reason = "non_finite_score"
            arm_s0["s0_passed"] = False
            arm_s0["eliminated_reason"] = reason
            eliminated_arms.append(
                {
                    "arm_id": arm_id,
                    "model_family": model_family,
                    "branch_name": branch_name,
                    "status": status,
                    "s0_passed": False,
                    "eliminated_reason": reason,
                    "error": str(error) if error is not None else None,
                    "behavioral_score": 0.0,
                    "simplicity_score": 0.0,
                    "latency_score": 0.0,
                    "composite_score": 0.0,
                }
            )
            continue

        s0_passing.append(
            {
                "arm_id": arm_id,
                "model_family": model_family,
                "branch_name": branch_name,
                "worktree_path": str(worktree_dir) if worktree_dir is not None else (str(raw_worktree) if raw_worktree else None),
                "status": status,
                "s0_passed": True,
                "diff_patch": diff_patch,
                "files_changed": files_changed,
                "insertions": insertions,
                "deletions": deletions,
                "net_loc_delta": net_loc_delta,
                "latency_ms": latency_ms,
                "metadata": dict(metadata) if isinstance(metadata, Mapping) else metadata,
                "behavioral_score": behavioral_score,
                "simplicity_score": simplicity_score,
                "latency_score": latency_score,
                "composite_score": composite_score,
            }
        )

    eliminated_arms.sort(key=lambda item: str(item["arm_id"]))
    s0_passing.sort(
        key=lambda item: (
            -float(item["composite_score"]),
            abs(int(item["net_loc_delta"])),
            str(item["arm_id"]),
        )
    )

    winner_arm_id: str | None = str(s0_passing[0]["arm_id"]) if s0_passing else None
    adversarial_critique: dict[str, Any] | None = None
    openrouter_model: str | None = None

    if enable_adversarial_judge and len(s0_passing) >= 2:
        valid_arm_ids = {str(item["arm_id"]) for item in s0_passing}
        custom_fn = adversarial_judge_fn or codex_judge_fn
        if custom_fn is not None:
            try:
                custom_verdict = custom_fn(s0_passing, s0_receipts)
            except Exception as exc:  # noqa: BLE001
                adversarial_critique = {
                    "status": "OFFLINE_FALLBACK",
                    "mode": "custom_judge",
                    "reason": f"judge_exception: {exc}",
                }
            else:
                if (
                    isinstance(custom_verdict, Mapping)
                    and isinstance(custom_verdict.get("winner_arm_id"), str)
                    and custom_verdict["winner_arm_id"] in valid_arm_ids
                ):
                    if _has_non_finite_float(custom_verdict) or (
                        "confidence" in custom_verdict
                        and isinstance(custom_verdict["confidence"], bool)
                    ):
                        adversarial_critique = {
                            "status": "OFFLINE_FALLBACK",
                            "mode": "custom_judge",
                            "reason": "non_finite_or_malformed_verdict",
                        }
                    else:
                        winner_arm_id = str(custom_verdict["winner_arm_id"])
                        adversarial_critique = {
                            "status": "COMPLETED",
                            "mode": "custom_judge",
                            **dict(custom_verdict),
                        }
                else:
                    bad_winner = (
                        custom_verdict.get("winner_arm_id")
                        if isinstance(custom_verdict, Mapping)
                        else None
                    )
                    adversarial_critique = {
                        "status": "OFFLINE_FALLBACK",
                        "mode": "custom_judge",
                        "reason": f"invalid_winner_arm_id: {bad_winner!r}",
                    }
        else:
            judge_winner, critique, used_model = _run_openrouter_adversarial_judge(
                s0_passing, s0_receipts
            )
            openrouter_model = used_model
            adversarial_critique = critique
            if judge_winner is not None and judge_winner in valid_arm_ids:
                winner_arm_id = judge_winner

    rankings = [
        {
            "arm_id": item["arm_id"],
            "model_family": item["model_family"],
            "branch_name": item["branch_name"],
            "status": item["status"],
            "s0_passed": True,
            "files_changed": item["files_changed"],
            "insertions": item["insertions"],
            "deletions": item["deletions"],
            "net_loc_delta": item["net_loc_delta"],
            "latency_ms": item["latency_ms"],
            "behavioral_score": item["behavioral_score"],
            "simplicity_score": item["simplicity_score"],
            "latency_score": item["latency_score"],
            "composite_score": item["composite_score"],
        }
        for item in s0_passing
    ]

    receipt = TournamentReceiptV1(
        schema_version=TOURNAMENT_RECEIPT_SCHEMA_VERSION,
        tournament_id=resolved_tournament_id,
        timestamp_utc=timestamp_utc,
        winner_arm_id=winner_arm_id,
        eliminated_arms=eliminated_arms,
        rankings=rankings,
        s0_receipts=s0_receipts,
        adversarial_critique=adversarial_critique,
        openrouter_model=openrouter_model,
        jev_call_id=jev_call_id,
        hmac_sha256="",
    )
    receipt.hmac_sha256 = sign_receipt_hmac(receipt.to_dict(), key=hmac_key)
    return receipt
