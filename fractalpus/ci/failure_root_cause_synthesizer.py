"""CI Failure & Flake Root-Cause Synthesizer.

Normalizes noisy CI failure logs across multiple PRs and jobs, classifies
each failure into a structured root-cause bucket, extracts concrete evidence
(pytest node IDs, lint rule codes, gate names, Blood locations, conflict
paths), deduplicates shared upstream failures across PRs via stable SHA-256
signatures, and emits exact safe local verification and rerun commands.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SYNTHESIS_SCHEMA_VERSION: str = "ci_failure_synthesis.v1"
ROOT_CAUSE_BUCKETS: tuple[str, ...] = (
    "real_regression",
    "transient_infra_flake",
    "gate_violation",
    "merge_conflict",
)

_MAX_SAMPLE_LINES = 5

_UNSAFE_EMITTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgit\s+push\s+--force\b", re.IGNORECASE),
    re.compile(r"\bgit\s+push\s+-f\b", re.IGNORECASE),
    re.compile(r"--no-verify\b", re.IGNORECASE),
)

# --- Log noise normalization patterns ---

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_WORKTREE_WIN_RE = re.compile(
    r"[A-Za-z]:[/\\]Fractalpus-worktrees[/\\][^/\\\s:\"'`]+[/\\]?",
    re.IGNORECASE,
)
_WORKTREE_GHA_LINUX_RE = re.compile(
    r"/home/runner/work/[^/\s:\"'`]+/[^/\s:\"'`]+/"
)
_WORKTREE_GHA_WIN_RE = re.compile(
    r"[A-Za-z]:[/\\]a[/\\][^/\\\s:\"'`]+[/\\][^/\\\s:\"'`]+[/\\]",
    re.IGNORECASE,
)
_WIN_TEMP_RE = re.compile(
    r"[A-Za-z]:[/\\]Users[/\\][^/\\\s:\"'`]+[/\\]AppData[/\\]Local[/\\]Temp[/\\][^\s:\"'`]*",
    re.IGNORECASE,
)
_UNIX_TEMP_RE = re.compile(
    r"(?:/tmp|/var/folders)/[^\s:\"'`]*"
)
_RUNNER_HOST_RE = re.compile(
    r"\b(?:runner-[a-z0-9-]+|fv-az\d+-\d+|ip-\d+-\d+-\d+-\d+)\b",
    re.IGNORECASE,
)
_RUNNER_KV_RE = re.compile(
    r"\b(?:host|hostname|runner(?:_name|_id)?|node)=[^\s,;)]+",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_PID_RE = re.compile(r"\bpid[=:\s]+\d+\b", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
_IN_DURATION_RE = re.compile(r"\bin\s+\d+(?:\.\d+)?\s*(?:ms|s|m|h)\b", re.IGNORECASE)
_PAREN_DURATION_RE = re.compile(r"\(\s*\d+(?:\.\d+)?\s*(?:ms|s)\s*\)", re.IGNORECASE)
_BARE_DURATION_RE = re.compile(r"\b\d+\.\d+\s*(?:ms|s)\b", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")

# --- Root-cause bucket patterns (evaluated in strict priority order) ---

_MERGE_CONFLICT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bCONFLICT\s*\((?:content|add/add|modify/delete|delete/modify|rename/[^)]+)\)", re.IGNORECASE),
    re.compile(r"\bMerge conflict in\b", re.IGNORECASE),
    re.compile(r"<{7}(?:\s|$)"),
    re.compile(r"\bcannot be merged\b", re.IGNORECASE),
    re.compile(r"\bfailed to push some refs\b", re.IGNORECASE),
    re.compile(r"\bnot mergeable\b", re.IGNORECASE),
    re.compile(r"\bAutomatic merge failed\b", re.IGNORECASE),
)

_GATE_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "windows_no_window_gate",
        (re.compile(r"\bwindows_no_window_gate\b", re.IGNORECASE),),
    ),
    (
        "check_organ_wiring",
        (
            re.compile(r"\bcheck_organ_wiring\b", re.IGNORECASE),
            re.compile(r"\bunwired\s+module\b", re.IGNORECASE),
            re.compile(r"\bshelfware\b", re.IGNORECASE),
            re.compile(r"\bverify_organ_wiring\b", re.IGNORECASE),
        ),
    ),
    (
        "anti_theater_guard",
        (re.compile(r"\banti_theater_guard\b", re.IGNORECASE),),
    ),
    (
        "tdd_slop_guard",
        (re.compile(r"\btdd_slop_guard\b", re.IGNORECASE),),
    ),
    (
        "public_hygiene",
        (
            re.compile(r"\bpublic_hygiene\b", re.IGNORECASE),
            re.compile(r"\bcheck_public_hygiene\b", re.IGNORECASE),
        ),
    ),
    (
        "ruff",
        (
            re.compile(r"\bruff\s+(?:check|format)\b", re.IGNORECASE),
            re.compile(r"\bWould reformat\b", re.IGNORECASE),
            re.compile(r"\bFound\s+\d+\s+errors?\b.*\bruff\b", re.IGNORECASE),
            re.compile(r"\bruff\b.*\b(?:error|failed|violation|lint|format)\b", re.IGNORECASE),
            re.compile(
                r":\d+:\d+:\s+(?:[EFWICNB]\d{3,4}|UP\d{3}|SIM\d{3}|RUF\d{3}|S\d{3}|PL[ERW]\d{4})\b"
            ),
        ),
    ),
)

_BOM_CRLF_GATE_RE = re.compile(
    r"(?:\bUTF-8\s+BOM\b|\bBOM\b.*\b(?:detected|found|forbidden|gate|error|fail)\b"
    r"|\bCRLF\b.*\b(?:detected|found|forbidden|gate|error|fail|line\s+ending)\b"
    r"|\bbyte\s+order\s+mark\b)",
    re.IGNORECASE,
)

_TRANSIENT_INFRA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bHTTP\s*50[234]\b", re.IGNORECASE),
    re.compile(r"\b50[234]\s+(?:Bad Gateway|Service Unavailable|Gateway Timeout)\b", re.IGNORECASE),
    re.compile(r"\b429\b|\bToo Many Requests\b|\brate[\s_-]?limit(?:ed|s)?\b", re.IGNORECASE),
    re.compile(r"\bECONNRESET\b|\bConnectionResetError\b|\bECONNREFUSED\b|\bETIMEDOUT\b"),
    re.compile(r"\bTimeoutError\b|\btimed\s+out\b", re.IGNORECASE),
    re.compile(r"\blost communication with the server\b", re.IGNORECASE),
    re.compile(r"\brunner has received a shutdown signal\b", re.IGNORECASE),
    re.compile(r"\btemporarily unavailable\b", re.IGNORECASE),
)

_REAL_REGRESSION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bFAILED\s+\S+::\S+"),
    re.compile(r"\bAssertionError\b"),
    re.compile(r"\bTraceback\s+\(most recent call last\)", re.IGNORECASE),
    re.compile(r"\b(?:TypeError|ValueError|KeyError|AttributeError|RuntimeError|IndexError)\b"),
    re.compile(r"\bblood\s+(?:test|check)\b", re.IGNORECASE),
    re.compile(r"[^\s:\"'`]+\.blood:\d+", re.IGNORECASE),
)

# --- Evidence extraction patterns ---

_TEST_NODE_RE = re.compile(
    r"(?:[\w./-]+/)?test_[\w.-]*\.py::[A-Za-z_][\w.:/\[\]-]*"
)
_RULE_CODE_LINE_RE = re.compile(
    r"\b(?:[EFWICNB]\d{3}|UP\d{3}|SIM\d{3}|RUF\d{3}|S\d{3}|PL[ERW]\d{4})\b"
)
_CONFLICT_PATH_RE = re.compile(
    r"Merge conflict in\s+([^\s\"'`]+)",
    re.IGNORECASE,
)
_BLOOD_ERROR_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.blood:\d+(?::\d+)?(?:\s*[:\-]\s*[^\n]{0,120})?)",
    re.IGNORECASE,
)
_BLOOD_FILE_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.blood)\b",
    re.IGNORECASE,
)
_FILE_LOC_RE = re.compile(
    r"\b((?:fractalpus|tests|scripts|src|lib|docs)/[A-Za-z0-9_./-]+\.(?:py|blood|md|json|toml|yml|yaml))\b"
)
_STANDALONE_FILE_LOC_RE = re.compile(
    r"\b([A-Za-z0-9_./-]+\.(?:py|blood)):(?:\d+)\b"
)

_ERROR_SIGNAL_RE = re.compile(
    r"(?:CONFLICT|Merge conflict|<<<<<<<|FAILED|ERROR|AssertionError|Traceback|"
    r"TypeError|ValueError|KeyError|AttributeError|TimeoutError|timed out|"
    r"ECONNRESET|ConnectionResetError|50[234]|429|rate limit|temporarily unavailable|"
    r"lost communication|shutdown signal|ruff|windows_no_window_gate|"
    r"check_organ_wiring|unwired module|shelfware|anti_theater_guard|"
    r"tdd_slop_guard|public_hygiene|BOM|CRLF|\.blood:\d+|:\d+:\d+:)",
    re.IGNORECASE,
)

_GATE_COMMANDS: dict[str, str] = {
    "check_organ_wiring": "python scripts/check_organ_wiring.py --audit-cli-shelfware",
    "anti_theater_guard": "python scripts/anti_theater_guard.py --strict",
    "tdd_slop_guard": "python scripts/tdd_slop_guard.py",
    "public_hygiene": "python scripts/check_public_hygiene.py",
}


@dataclass(frozen=True)
class PRFailureInput:
    """Normalized input describing a single CI failure observation."""

    pr_number: int | str | None = None
    job_name: str = ""
    run_id: int | str | None = None
    log_text: str = ""
    target_paths: tuple[str, ...] = ()
    commit_sha: str | None = None
    workflow_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "job_name": self.job_name,
            "run_id": self.run_id,
            "log_text": self.log_text,
            "target_paths": list(self.target_paths),
            "commit_sha": self.commit_sha,
            "workflow_name": self.workflow_name,
        }


@dataclass(frozen=True)
class FailureEvidence:
    """Concrete structured evidence extracted from failure logs."""

    test_nodes: tuple[str, ...] = ()
    rule_codes: tuple[str, ...] = ()
    gate_names: tuple[str, ...] = ()
    file_paths: tuple[str, ...] = ()
    blood_errors: tuple[str, ...] = ()
    conflict_paths: tuple[str, ...] = ()
    sample_lines: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_nodes": list(self.test_nodes),
            "rule_codes": list(self.rule_codes),
            "gate_names": list(self.gate_names),
            "file_paths": list(self.file_paths),
            "blood_errors": list(self.blood_errors),
            "conflict_paths": list(self.conflict_paths),
            "sample_lines": list(self.sample_lines),
        }


@dataclass(frozen=True)
class RootCauseCluster:
    """Deduplicated root-cause cluster across one or more PR failures."""

    bucket: str
    signature: str
    title: str
    affected_prs: tuple[str, ...]
    occurrence_count: int
    is_shared_across_prs: bool
    scope: str
    evidence: FailureEvidence
    local_verify_commands: tuple[str, ...]
    recommended_action: str
    run_ids: tuple[str, ...]
    job_names: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "signature": self.signature,
            "title": self.title,
            "affected_prs": list(self.affected_prs),
            "occurrence_count": self.occurrence_count,
            "is_shared_across_prs": self.is_shared_across_prs,
            "scope": self.scope,
            "evidence": self.evidence.to_dict(),
            "local_verify_commands": list(self.local_verify_commands),
            "recommended_action": self.recommended_action,
            "run_ids": list(self.run_ids),
            "job_names": list(self.job_names),
        }


def normalize_ci_log_noise(log_text: str) -> str:
    """Strip non-deterministic CI noise while preserving diagnostic tokens."""
    text = str(log_text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _ISO_TS_RE.sub("<TS>", text)
    text = _WORKTREE_WIN_RE.sub("<WORKTREE>/", text)
    text = _WORKTREE_GHA_LINUX_RE.sub("<WORKTREE>/", text)
    text = _WORKTREE_GHA_WIN_RE.sub("<WORKTREE>/", text)
    text = _WIN_TEMP_RE.sub("<TMP>", text)
    text = _UNIX_TEMP_RE.sub("<TMP>", text)
    text = _RUNNER_KV_RE.sub(lambda m: m.group(0).split("=", 1)[0] + "=<RUNNER>", text)
    text = _RUNNER_HOST_RE.sub("<RUNNER>", text)
    text = _IPV4_RE.sub("<IP>", text)
    text = _PID_RE.sub("pid=<PID>", text)
    text = _HEX_ADDR_RE.sub("<ADDR>", text)
    text = _IN_DURATION_RE.sub("in <DUR>", text)
    text = _PAREN_DURATION_RE.sub("(<DUR>)", text)
    text = _BARE_DURATION_RE.sub("<DUR>", text)

    cleaned_lines: list[str] = []
    for raw_line in text.split("\n"):
        line = _MULTI_SPACE_RE.sub(" ", raw_line).strip()
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _normalize_path(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    cleaned = cleaned.replace("<WORKTREE>/", "").lstrip("./")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    return cleaned


def _normalize_pr_id(raw: int | str | None) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text.lstrip("#").strip() or None


def _pr_sort_key(pr_id: str) -> tuple[int, int, str]:
    try:
        return (0, int(pr_id), pr_id)
    except ValueError:
        return (1, 0, pr_id)


def _coerce_input(item: PRFailureInput | Mapping[str, Any]) -> PRFailureInput:
    if isinstance(item, PRFailureInput):
        return item
    log_raw = item.get("log_text")
    if log_raw is None:
        log_raw = item.get("log")
    targets_raw = item.get("target_paths") or ()
    return PRFailureInput(
        pr_number=item.get("pr_number"),
        job_name=str(item.get("job_name") or ""),
        run_id=item.get("run_id"),
        log_text=str(log_raw or ""),
        target_paths=tuple(str(p) for p in targets_raw if str(p).strip()),
        commit_sha=str(item["commit_sha"]) if item.get("commit_sha") else None,
        workflow_name=str(item["workflow_name"]) if item.get("workflow_name") else None,
    )


def _detect_gates(clean_text: str) -> tuple[str, ...]:
    found: set[str] = set()
    for gate_name, patterns in _GATE_PATTERNS:
        if any(pat.search(clean_text) for pat in patterns):
            found.add(gate_name)
    if _BOM_CRLF_GATE_RE.search(clean_text) and "public_hygiene" not in found:
        found.add("public_hygiene")
    return tuple(sorted(found))


def _classify_bucket(clean_text: str, gate_names: tuple[str, ...]) -> str:
    if any(pat.search(clean_text) for pat in _MERGE_CONFLICT_PATTERNS):
        return "merge_conflict"
    if gate_names:
        return "gate_violation"
    if any(pat.search(clean_text) for pat in _TRANSIENT_INFRA_PATTERNS):
        return "transient_infra_flake"
    if any(pat.search(clean_text) for pat in _REAL_REGRESSION_PATTERNS):
        return "real_regression"
    return "real_regression"


def _extract_rule_codes(clean_text: str, gate_names: tuple[str, ...]) -> tuple[str, ...]:
    if "ruff" not in gate_names and not re.search(r":\d+:\d+:\s+[A-Z]", clean_text):
        return ()
    codes = {match.group(0) for match in _RULE_CODE_LINE_RE.finditer(clean_text)}
    return tuple(sorted(codes))


def _extract_sample_lines(clean_text: str) -> tuple[str, ...]:
    lines = [line.strip() for line in clean_text.split("\n") if line.strip()]
    if not lines:
        return ()
    signal_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if _ERROR_SIGNAL_RE.search(line):
            truncated = line[:240]
            if truncated not in seen:
                seen.add(truncated)
                signal_lines.append(truncated)
            if len(signal_lines) >= _MAX_SAMPLE_LINES:
                break
    if signal_lines:
        return tuple(signal_lines)
    return tuple(line[:240] for line in lines[:_MAX_SAMPLE_LINES])


def _extract_evidence(
    clean_text: str,
    target_paths: tuple[str, ...],
    gate_names: tuple[str, ...],
) -> FailureEvidence:
    test_nodes = sorted({_normalize_path(m.group(0)) for m in _TEST_NODE_RE.finditer(clean_text)})
    rule_codes = _extract_rule_codes(clean_text, gate_names)
    conflict_paths = sorted(
        {_normalize_path(m.group(1)) for m in _CONFLICT_PATH_RE.finditer(clean_text)}
    )
    blood_errors = sorted(
        {_normalize_path(m.group(1)).strip() for m in _BLOOD_ERROR_RE.finditer(clean_text)}
    )

    file_paths: set[str] = set()
    for p in target_paths:
        norm = _normalize_path(p)
        if norm:
            file_paths.add(norm)
    for p in conflict_paths:
        file_paths.add(p)
    for node in test_nodes:
        file_paths.add(node.split("::", 1)[0])
    for match in _BLOOD_FILE_RE.finditer(clean_text):
        file_paths.add(_normalize_path(match.group(1)))
    for match in _FILE_LOC_RE.finditer(clean_text):
        file_paths.add(_normalize_path(match.group(1)))
    for match in _STANDALONE_FILE_LOC_RE.finditer(clean_text):
        file_paths.add(_normalize_path(match.group(1)))

    sample_lines = _extract_sample_lines(clean_text)
    return FailureEvidence(
        test_nodes=tuple(test_nodes),
        rule_codes=rule_codes,
        gate_names=gate_names,
        file_paths=tuple(sorted(file_paths)),
        blood_errors=tuple(blood_errors),
        conflict_paths=tuple(conflict_paths),
        sample_lines=sample_lines,
    )


def _compute_signature(bucket: str, evidence: FailureEvidence, clean_text: str) -> str:
    parts: list[str] = [f"bucket={bucket}"]
    has_structured = False
    if evidence.conflict_paths:
        parts.append("conflicts=" + ",".join(evidence.conflict_paths))
        has_structured = True
    if evidence.gate_names:
        parts.append("gates=" + ",".join(evidence.gate_names))
        has_structured = True
    if evidence.rule_codes:
        parts.append("rules=" + ",".join(evidence.rule_codes))
        has_structured = True
    if evidence.test_nodes:
        parts.append("tests=" + ",".join(evidence.test_nodes))
        has_structured = True
    if evidence.blood_errors:
        parts.append("blood=" + ",".join(evidence.blood_errors))
        has_structured = True

    if not has_structured:
        fallback = "\n".join(evidence.sample_lines) if evidence.sample_lines else clean_text
        parts.append("text=" + fallback)

    canonical = "\n".join(parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _sanitize_commands(commands: Sequence[str]) -> tuple[str, ...]:
    safe: list[str] = []
    seen: set[str] = set()
    for raw in commands:
        cmd = str(raw or "").strip()
        if not cmd or cmd in seen:
            continue
        if any(pat.search(cmd) for pat in _UNSAFE_EMITTED_PATTERNS):
            continue
        seen.add(cmd)
        safe.append(cmd)
    return tuple(safe)


def _build_commands_and_action(
    bucket: str,
    evidence: FailureEvidence,
    run_ids: tuple[str, ...],
    combined_text: str,
) -> tuple[tuple[str, ...], str]:
    commands: list[str] = []

    if bucket == "merge_conflict":
        commands.extend(["git fetch origin main", "git rebase origin/main"])
        if evidence.conflict_paths:
            paths_str = " ".join(evidence.conflict_paths)
            commands.append(f"git status --short -- {paths_str}")
            action = (
                f"Rebase onto origin/main and resolve merge conflict(s) in: "
                f"{', '.join(evidence.conflict_paths)}."
            )
        else:
            action = "Rebase onto origin/main and resolve reported merge conflicts."
        return _sanitize_commands(commands), action

    if bucket == "gate_violation":
        py_files = [p for p in evidence.file_paths if p.endswith(".py")]
        for gate in evidence.gate_names:
            if gate == "ruff":
                target = " ".join(py_files) if py_files else "."
                commands.append(f"ruff check {target}")
            elif gate == "windows_no_window_gate":
                if evidence.file_paths:
                    commands.append(
                        f"python scripts/windows_no_window_gate.py --paths {' '.join(evidence.file_paths)}"
                    )
                else:
                    commands.append("python scripts/windows_no_window_gate.py")
            elif gate in _GATE_COMMANDS:
                commands.append(_GATE_COMMANDS[gate])
        if not commands:
            commands.append("ruff check .")
        detail = ", ".join(evidence.gate_names) or "repository gate"
        if evidence.rule_codes:
            detail += f" ({', '.join(evidence.rule_codes)})"
        action = f"Fix {detail} violation(s) and re-run the targeted gate command(s)."
        return _sanitize_commands(commands), action

    if bucket == "transient_infra_flake":
        if run_ids:
            for rid in run_ids:
                commands.append(f"gh run rerun {rid} --failed")
            action = (
                "Transient infrastructure/runner flake detected; rerun only failed "
                "job(s) via gh run rerun without modifying branch code."
            )
        else:
            action = (
                "Transient infrastructure/runner flake detected; no run_id provided. "
                "Wait with exponential backoff and rerun the failed job once upstream recovers."
            )
        return _sanitize_commands(commands), action

    # real_regression
    blood_files = sorted(
        {p for p in evidence.file_paths if p.endswith(".blood")}
    )
    if evidence.blood_errors or blood_files:
        verb = "test" if re.search(r"\b(?:blood\s+test|assert|test_)\b", combined_text, re.IGNORECASE) else "check"
        if blood_files:
            for bf in blood_files:
                commands.append(f"blood {verb} {bf}")
        else:
            commands.append(f"blood {verb}")
        action = "Reproduce the Blood compile/test failure locally, apply the minimal fix, and re-run Blood verification."
        return _sanitize_commands(commands), action

    if evidence.test_nodes:
        commands.append(f"pytest -q {' '.join(evidence.test_nodes)}")
        action = "Reproduce the failing pytest node(s) locally, fix the regression, and re-run targeted pytest."
        return _sanitize_commands(commands), action

    py_files = [p for p in evidence.file_paths if p.endswith(".py")]
    if py_files:
        commands.append(f"pytest -q {' '.join(py_files)}")
    else:
        commands.append("pytest -q")
    action = "Reproduce the regression locally, apply a minimal targeted fix, and re-run pytest."
    return _sanitize_commands(commands), action


def _build_title(bucket: str, evidence: FailureEvidence) -> str:
    if bucket == "merge_conflict":
        if evidence.conflict_paths:
            return f"Merge conflict in {', '.join(evidence.conflict_paths[:2])}"
        return "Merge conflict against base branch"
    if bucket == "gate_violation":
        gates = ", ".join(evidence.gate_names[:2]) or "gate"
        if evidence.rule_codes:
            return f"Gate violation ({gates}): {', '.join(evidence.rule_codes[:3])}"
        return f"Gate violation: {gates}"
    if bucket == "transient_infra_flake":
        if evidence.sample_lines:
            return f"Transient infra flake: {evidence.sample_lines[0][:90]}"
        return "Transient infrastructure flake"
    if evidence.test_nodes:
        return f"Regression in {', '.join(evidence.test_nodes[:2])}"
    if evidence.blood_errors:
        return f"Blood regression: {evidence.blood_errors[0][:90]}"
    if evidence.sample_lines:
        return f"Regression: {evidence.sample_lines[0][:90]}"
    return "Real regression failure"


def format_ci_failure_synthesis(report: Mapping[str, Any]) -> str:
    """Format a synthesis report into a plain-English wave triage summary."""
    total = int(report.get("total_failures", 0))
    cluster_count = int(report.get("cluster_count", 0))
    shared_count = int(report.get("shared_upstream_count", 0))
    pr_specific_count = int(report.get("pr_specific_count", 0))
    clusters = list(report.get("clusters") or ())

    if total == 0 or not clusters:
        return "CI Failure Synthesis: 0 failures reported (0 clusters)."

    lines: list[str] = [
        (
            f"CI Failure Synthesis: {total} failure(s) deduplicated into "
            f"{cluster_count} cluster(s) "
            f"({shared_count} shared upstream, {pr_specific_count} PR-specific)."
        )
    ]

    shared = [c for c in clusters if c.get("scope") == "shared_upstream"]
    specific = [c for c in clusters if c.get("scope") != "shared_upstream"]

    if shared:
        lines.append("")
        lines.append("Shared Upstream Clusters:")
        for c in shared:
            prs = ", ".join(f"#{p}" for p in (c.get("affected_prs") or ())) or "unknown PR"
            lines.append(
                f"- [{c.get('bucket')}] {c.get('title')} "
                f"(sig={c.get('signature')}, PRs: {prs}, count={c.get('occurrence_count')})"
            )
            for cmd in c.get("local_verify_commands") or ():
                lines.append(f"  cmd: {cmd}")
            action = str(c.get("recommended_action") or "").strip()
            if action:
                lines.append(f"  action: {action}")

    if specific:
        lines.append("")
        lines.append("PR-Specific Clusters:")
        for c in specific:
            prs = ", ".join(f"#{p}" for p in (c.get("affected_prs") or ())) or "unknown PR"
            lines.append(
                f"- [{c.get('bucket')}] {c.get('title')} "
                f"(sig={c.get('signature')}, PR: {prs}, count={c.get('occurrence_count')})"
            )
            for cmd in c.get("local_verify_commands") or ():
                lines.append(f"  cmd: {cmd}")
            action = str(c.get("recommended_action") or "").strip()
            if action:
                lines.append(f"  action: {action}")

    return "\n".join(lines)


def synthesize_ci_failures(
    failures: Sequence[PRFailureInput | Mapping[str, Any]],
) -> dict[str, Any]:
    """Deduplicate, bucket, and synthesize actionable root-cause clusters."""
    bucket_counts: dict[str, int] = {bucket: 0 for bucket in ROOT_CAUSE_BUCKETS}

    if not failures:
        empty_report: dict[str, Any] = {
            "schema_version": SYNTHESIS_SCHEMA_VERSION,
            "total_failures": 0,
            "cluster_count": 0,
            "shared_upstream_count": 0,
            "pr_specific_count": 0,
            "bucket_counts": bucket_counts,
            "clusters": [],
        }
        empty_report["summary_text"] = format_ci_failure_synthesis(empty_report)
        return empty_report

    grouped: dict[str, dict[str, Any]] = {}

    for raw_item in failures:
        item = _coerce_input(raw_item)
        clean_text = normalize_ci_log_noise(item.log_text)
        gate_names = _detect_gates(clean_text)
        bucket = _classify_bucket(clean_text, gate_names)
        evidence = _extract_evidence(clean_text, item.target_paths, gate_names)
        signature = _compute_signature(bucket, evidence, clean_text)

        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1

        entry = grouped.get(signature)
        if entry is None:
            entry = {
                "bucket": bucket,
                "signature": signature,
                "occurrence_count": 0,
                "prs": set(),
                "run_ids": set(),
                "job_names": set(),
                "test_nodes": set(),
                "rule_codes": set(),
                "gate_names": set(),
                "file_paths": set(),
                "blood_errors": set(),
                "conflict_paths": set(),
                "sample_lines": [],
                "sample_lines_seen": set(),
                "texts": [],
            }
            grouped[signature] = entry

        entry["occurrence_count"] += 1
        pr_id = _normalize_pr_id(item.pr_number)
        if pr_id:
            entry["prs"].add(pr_id)
        if item.run_id is not None and str(item.run_id).strip():
            entry["run_ids"].add(str(item.run_id).strip())
        if item.job_name.strip():
            entry["job_names"].add(item.job_name.strip())

        entry["test_nodes"].update(evidence.test_nodes)
        entry["rule_codes"].update(evidence.rule_codes)
        entry["gate_names"].update(evidence.gate_names)
        entry["file_paths"].update(evidence.file_paths)
        entry["blood_errors"].update(evidence.blood_errors)
        entry["conflict_paths"].update(evidence.conflict_paths)
        for line in evidence.sample_lines:
            if line not in entry["sample_lines_seen"] and len(entry["sample_lines"]) < _MAX_SAMPLE_LINES:
                entry["sample_lines_seen"].add(line)
                entry["sample_lines"].append(line)
        entry["texts"].append(clean_text)

    clusters: list[RootCauseCluster] = []
    for entry in grouped.values():
        affected_prs = tuple(sorted(entry["prs"], key=_pr_sort_key))
        is_shared = len(affected_prs) > 1
        scope = "shared_upstream" if is_shared else "pr_specific"
        run_ids = tuple(sorted(entry["run_ids"], key=_pr_sort_key))
        job_names = tuple(sorted(entry["job_names"]))

        merged_evidence = FailureEvidence(
            test_nodes=tuple(sorted(entry["test_nodes"])),
            rule_codes=tuple(sorted(entry["rule_codes"])),
            gate_names=tuple(sorted(entry["gate_names"])),
            file_paths=tuple(sorted(entry["file_paths"])),
            blood_errors=tuple(sorted(entry["blood_errors"])),
            conflict_paths=tuple(sorted(entry["conflict_paths"])),
            sample_lines=tuple(entry["sample_lines"]),
        )
        combined_text = "\n".join(entry["texts"])
        commands, action = _build_commands_and_action(
            entry["bucket"],
            merged_evidence,
            run_ids,
            combined_text,
        )
        title = _build_title(entry["bucket"], merged_evidence)
        clusters.append(
            RootCauseCluster(
                bucket=entry["bucket"],
                signature=entry["signature"],
                title=title,
                affected_prs=affected_prs,
                occurrence_count=entry["occurrence_count"],
                is_shared_across_prs=is_shared,
                scope=scope,
                evidence=merged_evidence,
                local_verify_commands=commands,
                recommended_action=action,
                run_ids=run_ids,
                job_names=job_names,
            )
        )

    clusters.sort(
        key=lambda c: (
            0 if c.is_shared_across_prs else 1,
            -c.occurrence_count,
            c.bucket,
            c.signature,
        )
    )

    shared_upstream_count = sum(1 for c in clusters if c.is_shared_across_prs)
    pr_specific_count = len(clusters) - shared_upstream_count

    report: dict[str, Any] = {
        "schema_version": SYNTHESIS_SCHEMA_VERSION,
        "total_failures": len(failures),
        "cluster_count": len(clusters),
        "shared_upstream_count": shared_upstream_count,
        "pr_specific_count": pr_specific_count,
        "bucket_counts": bucket_counts,
        "clusters": [c.to_dict() for c in clusters],
    }
    report["summary_text"] = format_ci_failure_synthesis(report)
    return report
