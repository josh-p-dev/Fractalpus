"""Offline-clone-only defensive security invariant sniper and deterministic PoC verifier.

All analysis runs exclusively against locally cloned git repositories with scrubbed
environments and zero network access. Automated PoC verification executes inside
temporary detached git worktrees that are always torn down in a ``finally`` block.
"""

from __future__ import annotations

# wiring-exempt: reason=Staged Rev 71 OURO02 module wired by OURO01 metabolic CLI/init (#2897) expiry=2027-01-31

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.metabolic import ledger as _ledger  # type: ignore[import-not-found]

    _LEDGER_AVAILABLE = _ledger is not None
except ImportError:
    _ledger = None
    _LEDGER_AVAILABLE = False

STATUS_VERIFIED_POC = "VERIFIED_POC"
STATUS_DISCARDED_NO_POC = "DISCARDED_NO_POC"
STATUS_DISCARDED_FLAKY_POC = "DISCARDED_FLAKY_POC"
REQUIRED_DETERMINISTIC_RUNS = 3
DECISION_EFFECT_PRODUCER = "metabolic.poc_security_sniper"

__all__ = [
    "DECISION_EFFECT_PRODUCER",
    "DeterministicPocReceipt",
    "InvariantFinding",
    "OfflineCloneOnlyError",
    "REQUIRED_DETERMINISTIC_RUNS",
    "STATUS_DISCARDED_FLAKY_POC",
    "STATUS_DISCARDED_NO_POC",
    "STATUS_VERIFIED_POC",
    "harvest_battle_forged_portal",
    "run_invariant_sweep",
    "validate_offline_clone_target",
    "verify_deterministic_poc",
]

_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist", "build"}
)

_URL_SCHEME_SLASH_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SINGLE_TOKEN_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_SCP_REMOTE_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:")
_WINDOWS_DRIVE_RE = re.compile(r"^(?:\\\\\?\\)?[A-Za-z]:(?:[\\/]|$)")

_SCRUB_ENV_SUBSTRINGS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
)
_SCRUB_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "GH_",
    "GITHUB_",
    "OPENROUTER_",
    "OPENAI_",
    "ANTHROPIC_",
    "JEV_",
    "CLOUDFLARE_",
    "PYPI_",
)
_SCRUB_ENV_EXACT: frozenset[str] = frozenset({"NPM_TOKEN", "DATABASE_URL"})

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\/:*?\"<>|\r\n]+", re.IGNORECASE),
    re.compile(r"[A-Za-z]:/Users/[^\\/:*?\"<>|\r\n]+", re.IGNORECASE),
    re.compile(r"/Users/[^/\s\"'<>|]+"),
    re.compile(r"/home/[^/\s\"'<>|]+"),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bxox[bp]-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:ghp|gho)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b(?:api_key|key|token|secret|password)\s*=\s*(['\"]?)(?!<REDACTED)[^\s'\",;&|]{6,}\1"
    ),
)


class OfflineCloneOnlyError(ValueError):
    """Raised when a remote URL or non-local target is passed instead of a local clone."""


@dataclass(frozen=True)
class InvariantFinding:
    """Single defensive static invariant finding inside a local offline clone."""

    finding_id: str
    file_path: str
    line_number: int
    category: str
    summary: str
    severity: str
    confidence: float


@dataclass(frozen=True)
class DeterministicPocReceipt:
    """Receipt capturing repeated unpatched-fail / patched-pass deterministic verification."""

    candidate_id: str
    status: str
    base_ref: str
    patched_ref: str
    test_command: tuple[str, ...]
    unpatched_exit_codes: tuple[int, ...]
    patched_exit_codes: tuple[int, ...]
    unpatched_fail_count: int
    patched_pass_count: int
    required_runs: int
    reason: str
    decision_effect: dict[str, Any]


@dataclass(frozen=True)
class _InvariantRule:
    category: str
    severity: str
    confidence: float
    summary: str
    pattern: re.Pattern[str]
    extensions: frozenset[str] | None = None


_INVARIANT_RULES: tuple[_InvariantRule, ...] = (
    _InvariantRule(
        category="dynamic_code_execution",
        severity="high",
        confidence=0.72,
        summary="Dynamic eval/exec call detected; verify untrusted input cannot reach it.",
        pattern=re.compile(r"\b(?:eval|exec)\s*\("),
        extensions=frozenset({".py", ".js", ".ts"}),
    ),
    _InvariantRule(
        category="shell_true_subprocess",
        severity="high",
        confidence=0.80,
        summary="subprocess invoked with shell=True; verify arguments are not user-controlled.",
        pattern=re.compile(r"\bshell\s*=\s*True\b"),
        extensions=frozenset({".py"}),
    ),
    _InvariantRule(
        category="unsafe_deserialization",
        severity="high",
        confidence=0.78,
        summary="Unsafe pickle/yaml.load call detected; prefer safe loaders or structured formats.",
        pattern=re.compile(
            r"\b(?:pickle\.loads?\s*\(|yaml\.load\s*\((?!.*SafeLoader))"
        ),
        extensions=frozenset({".py"}),
    ),
    _InvariantRule(
        category="sql_string_interpolation",
        severity="high",
        confidence=0.70,
        summary="Possible SQL string formatting/concatenation; use parameterized queries.",
        pattern=re.compile(
            r"\b(?:execute|executemany)\s*\(\s*(?:f[\"']|[\"'][^\"']*[\"']\s*(?:%|\+|\.format\s*\())"
        ),
        extensions=frozenset({".py", ".js", ".ts", ".go"}),
    ),
    _InvariantRule(
        category="hardcoded_secret_assignment",
        severity="medium",
        confidence=0.60,
        summary="Possible hardcoded secret literal assignment detected.",
        pattern=re.compile(
            r"(?i)\b(?:password|passwd|secret|api_key|access_token)\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']"
        ),
    ),
    _InvariantRule(
        category="dom_xss_sink",
        severity="medium",
        confidence=0.68,
        summary="Direct HTML injection sink (innerHTML/dangerouslySetInnerHTML) detected.",
        pattern=re.compile(r"\b(?:innerHTML|dangerouslySetInnerHTML)\b"),
        extensions=frozenset({".js", ".ts"}),
    ),
    _InvariantRule(
        category="solidity_auth_or_delegatecall",
        severity="high",
        confidence=0.76,
        summary="Solidity tx.origin or delegatecall usage detected; review authorization boundaries.",
        pattern=re.compile(r"\b(?:tx\.origin|delegatecall)\b"),
        extensions=frozenset({".sol"}),
    ),
    _InvariantRule(
        category="rust_unsafe_block",
        severity="medium",
        confidence=0.62,
        summary="Rust unsafe block or function detected; verify memory safety invariants.",
        pattern=re.compile(r"\bunsafe\s*(?:\{|fn\b)"),
        extensions=frozenset({".rs"}),
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_consumer_id(consumer_id: str) -> str:
    normalized = consumer_id.strip() if isinstance(consumer_id, str) else ""
    if not normalized:
        raise ValueError("consumer_id must be a non-empty string")
    if normalized == DECISION_EFFECT_PRODUCER:
        raise ValueError(
            f"consumer_id must be distinct from producer_id ({DECISION_EFFECT_PRODUCER!r})"
        )
    return normalized


def _build_decision_effect(
    *,
    consumer_id: str,
    action: str,
    activation_mechanism: str,
    behavioral_delta: Mapping[str, Any],
    metrics: Mapping[str, Any],
    metadata: Mapping[str, Any],
    crashes: int = 0,
) -> dict[str, Any]:
    delta = dict(behavioral_delta)
    observed_work = bool(delta.get("changed")) and crashes == 0
    return {
        "schema": "DecisionEffectV1",
        "schema_version": "DecisionEffectV1",
        "producer_id": DECISION_EFFECT_PRODUCER,
        "consumer_id": consumer_id,
        "timestamp_utc": _utc_now_iso(),
        "default_on": True,
        "activation_mode": "default_on",
        "activation_mechanism": activation_mechanism,
        "provenance": "live_execution",
        "crashes": crashes,
        "state": "EFFECTIVE" if observed_work else "INVOKED",
        "action": action,
        "behavioral_delta": delta,
        "metrics": dict(metrics),
        "metadata": dict(metadata),
    }


def _build_scrubbed_env(
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], int]:
    source = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    removed_count = 0
    for key, value in source.items():
        upper_key = key.upper()
        should_remove = (
            upper_key in _SCRUB_ENV_EXACT
            or any(upper_key.startswith(prefix) for prefix in _SCRUB_ENV_PREFIXES)
            or any(token in upper_key for token in _SCRUB_ENV_SUBSTRINGS)
        )
        if should_remove:
            removed_count += 1
        else:
            clean[key] = value
    return clean, removed_count


def _scrub_text(text: str) -> str:
    scrubbed = text
    for pattern in _LOCAL_PATH_PATTERNS:
        scrubbed = pattern.sub("<LOCAL_USER_PATH>", scrubbed)
    for pattern in _SECRET_PATTERNS:
        scrubbed = pattern.sub("<REDACTED_SECRET>", scrubbed)
    return scrubbed


def _contains_unscrubbed_sensitive_data(serialized: str) -> bool:
    for pattern in _LOCAL_PATH_PATTERNS:
        if pattern.search(serialized):
            return True
    for pattern in _SECRET_PATTERNS:
        if pattern.search(serialized):
            return True
    return False


def _clamp_confidence(value: Any, default: float = 0.5) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        numeric = default
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric


def _make_finding_id(file_path: str, line_number: int, category: str, summary: str) -> str:
    digest = hashlib.sha256(
        f"{file_path}:{line_number}:{category}:{summary}".encode("utf-8", errors="replace")
    ).hexdigest()[:12]
    return f"inv-{digest}"


def _is_windows_drive_path(raw: str) -> bool:
    return bool(_WINDOWS_DRIVE_RE.match(raw))


def validate_offline_clone_target(target: str | Path) -> Path:
    """Validate that *target* is an existing local directory, never a URL or remote ref."""
    if target is None:
        raise OfflineCloneOnlyError("Offline clone target cannot be None.")

    raw_unstripped = os.fspath(target) if isinstance(target, Path) else str(target)
    if "\x00" in raw_unstripped:
        raise OfflineCloneOnlyError("Offline clone target must not contain null bytes.")

    raw = raw_unstripped.strip()
    if not raw:
        raise OfflineCloneOnlyError("Offline clone target must be a non-empty local path.")

    lower_raw = raw.lower()
    if lower_raw.startswith("git@"):
        raise OfflineCloneOnlyError(
            f"Remote git SSH target rejected; offline local clone required: {raw!r}"
        )

    if _URL_SCHEME_SLASH_RE.match(raw):
        raise OfflineCloneOnlyError(
            f"URL target rejected; offline local clone required: {raw!r}"
        )

    if not _is_windows_drive_path(raw):
        if _SINGLE_TOKEN_SCHEME_RE.match(raw):
            raise OfflineCloneOnlyError(
                f"URI scheme target rejected; offline local clone required: {raw!r}"
            )
        if _SCP_REMOTE_RE.match(raw):
            head = raw.split("@", 1)[0]
            if "/" not in head and "\\" not in head:
                raise OfflineCloneOnlyError(
                    f"SCP-style remote target rejected; offline local clone required: {raw!r}"
                )

    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise OfflineCloneOnlyError(f"Offline clone path does not exist: {path}")
    if not path.is_dir():
        raise OfflineCloneOnlyError(f"Offline clone path is not a directory: {path}")
    return path


def _normalize_micro_mind_item(
    rel_path: str, item: Mapping[str, Any]
) -> InvariantFinding | None:
    if not isinstance(item, Mapping):
        return None
    category = str(item.get("category") or "micro_mind_invariant").strip()
    summary = str(item.get("summary") or "Invariant anomaly reported by micro_mind.").strip()
    severity = str(item.get("severity") or "medium").strip().lower()
    try:
        line_number = max(1, int(item.get("line_number", 1)))
    except (TypeError, ValueError):
        line_number = 1
    confidence = _clamp_confidence(item.get("confidence", 0.5))
    finding_id = str(
        item.get("finding_id") or _make_finding_id(rel_path, line_number, category, summary)
    ).strip()
    return InvariantFinding(
        finding_id=finding_id,
        file_path=rel_path,
        line_number=line_number,
        category=category,
        summary=summary,
        severity=severity,
        confidence=confidence,
    )


def run_invariant_sweep(
    repo_dir: str | Path,
    *,
    file_globs: Sequence[str] = ("*.py", "*.js", "*.ts", "*.go", "*.rs", "*.sol"),
    micro_mind: Callable[[str, str], Sequence[Mapping[str, Any]]] | None = None,
) -> list[InvariantFinding]:
    """Perform a zero-history defensive static invariant sweep over a local clone."""
    root = validate_offline_clone_target(repo_dir)
    findings: list[InvariantFinding] = []
    globs = tuple(file_globs)

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            if not any(fnmatch.fnmatch(filename, pattern) for pattern in globs):
                continue
            file_path = Path(dirpath) / filename
            try:
                raw_bytes = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw_bytes:
                continue

            content = raw_bytes.decode("utf-8", errors="replace")
            rel_path = file_path.relative_to(root).as_posix()
            suffix = file_path.suffix.lower()

            for line_number, line in enumerate(content.splitlines(), start=1):
                for rule in _INVARIANT_RULES:
                    if rule.extensions is not None and suffix not in rule.extensions:
                        continue
                    if rule.pattern.search(line):
                        findings.append(
                            InvariantFinding(
                                finding_id=_make_finding_id(
                                    rel_path, line_number, rule.category, rule.summary
                                ),
                                file_path=rel_path,
                                line_number=line_number,
                                category=rule.category,
                                summary=rule.summary,
                                severity=rule.severity,
                                confidence=rule.confidence,
                            )
                        )

            if micro_mind is not None:
                extra_items = micro_mind(rel_path, content) or ()
                for item in extra_items:
                    normalized = _normalize_micro_mind_item(rel_path, item)
                    if normalized is not None:
                        findings.append(normalized)

    findings.sort(key=lambda f: (f.file_path, f.line_number, f.category, f.finding_id))
    return findings


def _validate_git_ref(ref: str, name: str) -> str:
    if not isinstance(ref, str):
        raise ValueError(f"{name} must be a non-empty string")
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError(f"{name} must be a non-empty string")
    if cleaned.startswith("-"):
        raise ValueError(f"{name} must not start with '-' (git option injection rejected)")
    if "\x00" in cleaned:
        raise ValueError(f"{name} must not contain null bytes")
    return cleaned


def _run_command_attempts(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    runs: int,
    timeout_s: float,
) -> tuple[int, ...]:
    exit_codes: list[int] = []
    cmd_list = list(command)
    for _ in range(runs):
        try:
            proc = subprocess.run(
                cmd_list,
                cwd=str(cwd),
                env=dict(env),
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            exit_codes.append(int(proc.returncode))
        except subprocess.TimeoutExpired:
            exit_codes.append(-1)
        except OSError:
            exit_codes.append(127)
    return tuple(exit_codes)


def verify_deterministic_poc(
    repo_dir: str | Path,
    *,
    candidate_id: str,
    base_ref: str,
    patched_ref: str,
    test_command: Sequence[str] | None,
    required_runs: int = REQUIRED_DETERMINISTIC_RUNS,
    timeout_s: float = 60.0,
    consumer_id: str = "metabolic.triple_lock_gate",
) -> DeterministicPocReceipt:
    """Verify a PoC deterministically against temporary detached git worktrees."""
    root = validate_offline_clone_target(repo_dir)
    if required_runs < 1:
        raise ValueError("required_runs must be >= 1")
    if timeout_s <= 0:
        raise ValueError("timeout_s must be > 0")
    normalized_consumer_id = _validate_consumer_id(consumer_id)

    if isinstance(test_command, (str, bytes)):
        raise TypeError("test_command must be a sequence of string arguments, not str/bytes")

    cmd_tuple = tuple(str(arg) for arg in test_command) if test_command is not None else ()
    if not cmd_tuple:
        effect = _build_decision_effect(
            consumer_id=normalized_consumer_id,
            action="verify_deterministic_poc",
            activation_mechanism="metabolic.poc_security_sniper.verify_deterministic_poc",
            behavioral_delta={
                "status": STATUS_DISCARDED_NO_POC,
                "unpatched_fail_count": 0,
                "patched_pass_count": 0,
                "steps_harvested": 0,
                "changed": True,
            },
            metrics={
                "required_runs": required_runs,
                "unpatched_fail_count": 0,
                "patched_pass_count": 0,
            },
            metadata={
                "candidate_id": candidate_id,
                "status": STATUS_DISCARDED_NO_POC,
                "scrubbed_env_keys_count": 0,
                "worktrees_cleaned": True,
                "ledger_available": _LEDGER_AVAILABLE,
            },
        )
        return DeterministicPocReceipt(
            candidate_id=candidate_id,
            status=STATUS_DISCARDED_NO_POC,
            base_ref=str(base_ref),
            patched_ref=str(patched_ref),
            test_command=(),
            unpatched_exit_codes=(),
            patched_exit_codes=(),
            unpatched_fail_count=0,
            patched_pass_count=0,
            required_runs=required_runs,
            reason="Empty or missing test_command; deterministic PoC verification skipped.",
            decision_effect=effect,
        )

    clean_base_ref = _validate_git_ref(base_ref, "base_ref")
    clean_patched_ref = _validate_git_ref(patched_ref, "patched_ref")
    scrubbed_env, scrubbed_env_keys_count = _build_scrubbed_env()

    unpatched_exit_codes: tuple[int, ...] = ()
    patched_exit_codes: tuple[int, ...] = ()
    added_worktrees: list[Path] = []
    worktrees_cleaned = True
    worktree_error: str | None = None

    with tempfile.TemporaryDirectory(prefix="fractalpus_poc_") as tmp_root:
        tmp_path = Path(tmp_root)
        base_wt = tmp_path / "base"
        patched_wt = tmp_path / "patched"

        try:
            for wt_dir, ref in ((base_wt, clean_base_ref), (patched_wt, clean_patched_ref)):
                proc = subprocess.run(
                    ["git", "-C", str(root), "worktree", "add", "--detach", str(wt_dir), ref],
                    env=scrubbed_env,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if proc.returncode != 0:
                    worktree_error = (
                        f"git worktree add failed for ref {ref!r} (rc={proc.returncode}): "
                        f"{(proc.stderr or proc.stdout).strip()}"
                    )
                    break
                added_worktrees.append(wt_dir)

            if worktree_error is None:
                unpatched_exit_codes = _run_command_attempts(
                    cmd_tuple,
                    cwd=base_wt,
                    env=scrubbed_env,
                    runs=required_runs,
                    timeout_s=timeout_s,
                )
                patched_exit_codes = _run_command_attempts(
                    cmd_tuple,
                    cwd=patched_wt,
                    env=scrubbed_env,
                    runs=required_runs,
                    timeout_s=timeout_s,
                )
        finally:
            for wt_dir in added_worktrees:
                rm_proc = subprocess.run(
                    ["git", "-C", str(root), "worktree", "remove", "--force", str(wt_dir)],
                    env=scrubbed_env,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if rm_proc.returncode != 0:
                    worktrees_cleaned = False
            subprocess.run(
                ["git", "-C", str(root), "worktree", "prune"],
                env=scrubbed_env,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )

    unpatched_fail_count = sum(1 for code in unpatched_exit_codes if code != 0)
    patched_pass_count = sum(1 for code in patched_exit_codes if code == 0)

    if worktree_error is not None:
        status = STATUS_DISCARDED_NO_POC
        reason = worktree_error
    elif unpatched_fail_count == required_runs and patched_pass_count == required_runs:
        status = STATUS_VERIFIED_POC
        reason = (
            f"Deterministic PoC verified: unpatched failed {unpatched_fail_count}/{required_runs} "
            f"and patched passed {patched_pass_count}/{required_runs}."
        )
    elif unpatched_fail_count == 0 or patched_pass_count == 0:
        status = STATUS_DISCARDED_NO_POC
        reason = (
            f"No deterministic PoC: unpatched failed {unpatched_fail_count}/{required_runs} "
            f"and patched passed {patched_pass_count}/{required_runs}."
        )
    else:
        status = STATUS_DISCARDED_FLAKY_POC
        reason = (
            f"Flaky PoC discarded: unpatched failed {unpatched_fail_count}/{required_runs} "
            f"and patched passed {patched_pass_count}/{required_runs}."
        )

    effect = _build_decision_effect(
        consumer_id=normalized_consumer_id,
        action="verify_deterministic_poc",
        activation_mechanism="metabolic.poc_security_sniper.verify_deterministic_poc",
        behavioral_delta={
            "status": status,
            "unpatched_fail_count": unpatched_fail_count,
            "patched_pass_count": patched_pass_count,
            "steps_harvested": 0,
            "changed": bool(status),
        },
        metrics={
            "required_runs": required_runs,
            "unpatched_fail_count": unpatched_fail_count,
            "patched_pass_count": patched_pass_count,
        },
        metadata={
            "candidate_id": candidate_id,
            "status": status,
            "scrubbed_env_keys_count": scrubbed_env_keys_count,
            "worktrees_cleaned": worktrees_cleaned,
            "ledger_available": _LEDGER_AVAILABLE,
        },
    )
    return DeterministicPocReceipt(
        candidate_id=candidate_id,
        status=status,
        base_ref=clean_base_ref,
        patched_ref=clean_patched_ref,
        test_command=cmd_tuple,
        unpatched_exit_codes=unpatched_exit_codes,
        patched_exit_codes=patched_exit_codes,
        unpatched_fail_count=unpatched_fail_count,
        patched_pass_count=patched_pass_count,
        required_runs=required_runs,
        reason=reason,
        decision_effect=effect,
    )


def harvest_battle_forged_portal(
    *,
    candidate_id: str,
    target_repo: str,
    test_command: Sequence[str],
    findings: Sequence[InvariantFinding] = (),
    outcome_status: str = STATUS_DISCARDED_NO_POC,
    consumer_id: str = "auto_composer.genius_capsule",
) -> dict[str, Any]:
    """Export a zero-secret ``smartscript.v2`` Portal spec for Auto-Composer reuse."""
    normalized_consumer_id = _validate_consumer_id(consumer_id)
    if isinstance(test_command, (str, bytes)):
        raise TypeError("test_command must be a sequence of string arguments, not str/bytes")

    safe_candidate_id = _scrub_text(str(candidate_id))
    safe_target_repo = _scrub_text(str(target_repo))
    safe_command = [_scrub_text(str(part)) for part in test_command]
    safe_outcome = _scrub_text(str(outcome_status))

    portal_digest = hashlib.sha256(
        f"{safe_candidate_id}:{safe_target_repo}:{safe_outcome}".encode("utf-8", errors="replace")
    ).hexdigest()[:12]
    portal_id = f"portal-poc-{portal_digest}"

    reusable_steps: list[dict[str, Any]] = [
        {
            "step": 1,
            "kind": "validate_offline_clone",
            "target_repo": safe_target_repo,
        },
        {
            "step": 2,
            "kind": "invariant_sweep",
            "findings_count": len(findings),
            "categories": sorted({_scrub_text(f.category) for f in findings}),
        },
        {
            "step": 3,
            "kind": "deterministic_poc_command",
            "command": safe_command,
            "required_runs": REQUIRED_DETERMINISTIC_RUNS,
        },
    ]

    steps_harvested = len(reusable_steps)
    effect = _build_decision_effect(
        consumer_id=normalized_consumer_id,
        action="harvest_battle_forged_portal",
        activation_mechanism="metabolic.poc_security_sniper.harvest_battle_forged_portal",
        behavioral_delta={
            "status": safe_outcome,
            "unpatched_fail_count": 0,
            "patched_pass_count": 0,
            "steps_harvested": steps_harvested,
            "changed": steps_harvested > 0,
        },
        metrics={
            "reusable_steps_count": steps_harvested,
            "findings_count": len(findings),
        },
        metadata={
            "portal_id": portal_id,
            "candidate_id": safe_candidate_id,
            "outcome_status": safe_outcome,
            "ledger_available": _LEDGER_AVAILABLE,
        },
    )

    payload: dict[str, Any] = {
        "schema": "smartscript.v2",
        "portal_id": portal_id,
        "candidate_id": safe_candidate_id,
        "target_repo": safe_target_repo,
        "outcome_status": safe_outcome,
        "reusable_steps": reusable_steps,
        "zero_secret_verified": False,
        "genius_capsule_ready": True,
        "decision_effect": effect,
    }
    serialized = json.dumps(payload, sort_keys=True)
    payload["zero_secret_verified"] = not _contains_unscrubbed_sensitive_data(serialized)
    return payload
