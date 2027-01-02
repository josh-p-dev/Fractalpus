"""Auto-CI-Triage Sniper v2: deterministic + optional Jev failure triage & dispatch.

Polls open PRs with failing status checks, downloads the failing job log
snippet via ``gh run view``, classifies the failure family and granular
deterministic category, writes a bounded sniper brief, routes fail-open
Comms v2 alerts to ``@cos`` and ``#ci-heal``, deduplicates by
``(pr_number, head_sha)``, tracks Mean-Time-To-Green (MTTG), and dispatches
a focused 1-hop ``ci-triage-sniper`` on the PR's existing worktree.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import math
import os
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fractalpus.bus_io import file_lock
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

FAILURE_FAMILIES: tuple[str, ...] = (
    "isolated_test_failure",
    "static_lint_or_guard",
    "missing_env_unkeyed_ci",
    "merge_conflict",
    "infra_billing_or_quota",
    "infra_flake",
)

FAILURE_FAMILY_CRITERIA: dict[str, str] = {
    "isolated_test_failure": (
        "Failing unit/integration test, assertion error, or broken import/module path."
    ),
    "static_lint_or_guard": (
        "Static analysis failure: ruff/flake8/black lint, mypy/pyright/tsc type error, "
        "hygiene check, or anti-theater guard violation."
    ),
    "missing_env_unkeyed_ci": (
        "Missing API key, secret, or required environment variable in unkeyed CI."
    ),
    "merge_conflict": (
        "Git merge conflict markers or automatic merge failure against target branch."
    ),
    "infra_billing_or_quota": (
        "External GitHub Actions billing, spending limit, payment failure, runner quota, "
        "or zero-step job start failure (not fixable by a code PR)."
    ),
    "infra_flake": (
        "Transient CI runner, network, TLS, rate-limit, or 502/503 infrastructure flake."
    ),
}

_FAMILY_DIRECTIVES: dict[str, str] = {
    "isolated_test_failure": (
        "Reproduce the failing pytest/test case locally, fix the root cause, and push a clean commit."
    ),
    "static_lint_or_guard": (
        "Fix the reported lint, type, formatting, hygiene, or anti-theater guard violation and re-verify locally."
    ),
    "missing_env_unkeyed_ci": (
        "Ensure tests/code gracefully skip or fall back when optional secrets are absent in unkeyed CI."
    ),
    "merge_conflict": (
        "Rebase or merge origin/main into the PR branch and resolve all conflict markers."
    ),
    "infra_billing_or_quota": (
        "External CI billing/quota/runner-start blocker: do NOT dispatch code-fix snipers; "
        "notify @l0/@cos to resolve account billing, spending limit, or runner quota."
    ),
    "infra_flake": (
        "Confirm transient CI runner/network flake; rerun failed job if no code regression exists."
    ),
}

DETERMINISTIC_CI_CATEGORIES: tuple[str, ...] = (
    "lint",
    "type",
    "import",
    "test_regression",
    "merge_conflict",
    "missing_env",
    "infra_billing_or_quota",
    "infra_flake",
)

_FAILING_CHECK_STATES: frozenset[str] = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
)
_GREEN_CHECK_STATES: frozenset[str] = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_POLICY_REVIEW_LABEL: str = "policy-change-reviewed"
_HELD_IMMUTABLE_RAIL_TOKENS: tuple[str, ...] = (
    "immutable_rail_modified",
    "immutable-rail",
    "immutable_rail",
    "immutable rail",
    "immutable rails guard",
)
_HELD_IMMUTABLE_RAIL_LOG_TOKENS: tuple[str, ...] = (
    *_HELD_IMMUTABLE_RAIL_TOKENS,
    _POLICY_REVIEW_LABEL,
)
_UNRELATED_CODE_FAILURE_RE = re.compile(
    r"(?im)("
    r"\b(?:failed|error)\s+[A-Za-z0-9_./\\-]+\.py::"
    r"|={2,}\s*(?:failures|errors)\s*={2,}"
    r"|\b\d+\s+failed\b"
    r"|\bassertionerror\b"
    r"|\bimporterror\b"
    r"|\bmodulenotfounderror\b"
    r"|\bcannot import name\b"
    r"|\bsyntaxerror\b"
    r"|\btraceback \(most recent call last\)"
    r"|\bruff\b.*\b(?:found\s+[1-9]\d*\s+error|failed|would reformat)\b"
    r"|\bfound\s+[1-9]\d*\s+error\b"
    r"|\b(?:flake8|black|mypy|pyright)\b.*\berror\b"
    r"|:\d+:\d+:\s*[efw]\d{3}\b"
    r"|\berror ts\d+\b"
    r"|\banti_theater_guard\b.*\b(?:fail|error|violation|blocked)\b"
    r"|\bcheck_public_hygiene\b.*\b(?:fail|error|violation|hit)\b"
    r"|\bmerge conflict\b"
    r"|\bconflict \(content\)"
    r"|<<<<<<< head"
    r"|\bautomatic merge failed\b"
    r"|\bpytest\b.*\b(?:failed|error)\b"
    r")"
)
_COMMS_ALERT_TARGETS: tuple[str, ...] = ("@cos", "#ci-heal")
_INFRA_BILLING_ALERT_TARGETS: tuple[str, ...] = ("@l0", "@cos")
BILLING_QUOTA_ALERT_COOLDOWN_SEC: float = 3600.0
_ZERO_STEP_LOG_RE = re.compile(
    r'(?:"steps"\s*:\s*\[\s*\]|\bsteps\s*:\s*\[\s*\]|\b0\s+steps?\b|\bno\s+steps?\s+(?:executed|ran|were\s+run)\b)'
)
_BILLING_QUOTA_TOKENS: tuple[str, ...] = (
    "recent account payments have failed",
    "account payments",
    "spending limit needs to be increased",
    "spending limit",
    "billing limit",
    "billing",
    "payment failed",
    "account payments have failed",
    "actions minutes",
    "minutes quota",
    "runner quota",
    "hosted runner quota",
    "quota exceeded",
    "job was not started",
    "job was not acquired by runner",
    "no hosted runner",
    "actions is disabled",
    "your account is locked",
    "account is locked",
    "job failed before starting",
    "failed to start",
    "could not be provisioned",
    "runner could not be provisioned",
)

_RUN_JOB_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
_RUN_ONLY_RE = re.compile(r"/actions/runs/(\d+)")
_TS_ERROR_RE = re.compile(r"\berror ts\d+\b")
_TSC_TOKEN_RE = re.compile(r"\btsc\b")
_TYPE_INCOMPAT_ARG_RE = re.compile(r"argument .* has incompatible type")
_LINT_CODE_RE = re.compile(r"\b[efw]\d{3}\b")
_URL_RE = re.compile(r"https?://\S+")

_SUSPECT_EXT = r"(?:py|ts|tsx|js|jsx|rs|go|toml|json|yml|yaml|md)"
_PYTEST_PATH_RE = re.compile(
    rf"\b(?:FAILED|ERROR)\s+([A-Za-z0-9_./\\-]+\.{_SUSPECT_EXT})(?:::|$|\s)"
)
_TRACEBACK_FILE_RE = re.compile(rf'File\s+["\']([^"\']+\.{_SUSPECT_EXT})["\']')
_DIAG_PATH_RE = re.compile(
    rf"(?m)(?:^|\s)([A-Za-z0-9_./\\-]+\.{_SUSPECT_EXT})(?::\d+(?::\d+)?|\(\d+,\d+\)):"
)
_GENERIC_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\:-])((?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.{_SUSPECT_EXT})(?![A-Za-z0-9_./-])"
)


def _now_ts() -> float:
    return time.time()


def _utc_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else _now_ts()))


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def _normalize_suspect_path(raw: str) -> str:
    cleaned = raw.strip().strip("\"'").rstrip(":,);]")
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or "://" in cleaned:
        return ""
    return cleaned


def _is_valid_relative_repo_path(norm: str) -> bool:
    if not norm or norm.startswith("/") or ".." in Path(norm).parts:
        return False
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        return False
    return True


def _exists_inside_repo(repo_root: Path, rel_path: str) -> bool:
    try:
        root_resolved = repo_root.resolve()
        candidate_resolved = (root_resolved / rel_path).resolve()
        candidate_resolved.relative_to(root_resolved)
        return candidate_resolved.is_file()
    except (OSError, ValueError):
        return False


def _is_allowed_suspect_path(
    norm: str,
    *,
    repo_root: Path | None = None,
    enforce_repo_exists: bool = False,
) -> bool:
    """Return True if ``norm`` is a plausible repo file (rejects bare prose like ``Node.js``)."""
    if not _is_valid_relative_repo_path(norm):
        return False
    if repo_root is not None:
        if _exists_inside_repo(repo_root, norm):
            return True
        if enforce_repo_exists:
            return False
        # Without a git checkout (e.g. isolated unit-test tmp_path), still reject
        # bare filenames such as Node.js / Vue.js / Next.js / Python.py that do not
        # exist on disk, while preserving real relative paths with a separator.
        return "/" in norm
    if "/" not in norm:
        stem = norm.rsplit(".", 1)[0] if "." in norm else norm
        if not stem or not (stem.isupper() or "_" in stem or "-" in stem or stem.startswith("test")):
            return False
    return True


def extract_suspect_files(
    log_text: str,
    *,
    max_files: int | None = None,
    repo_root: Path | None = None,
    changed_files: Sequence[str] | None = None,
) -> tuple[list[str], int]:
    """Extract deduplicated suspect file paths from CI failure logs.

    Passes all valid deduplicated suspect files by default (no invented
    file-count truncation); ``max_files`` is honored only if a caller
    explicitly passes a non-negative integer bound.
    """
    text = log_text or ""
    if not text:
        return [], 0

    root = Path(repo_root).resolve() if repo_root is not None else None
    enforce_repo_exists = bool(root is not None and (root / ".git").exists())
    changed_set: set[str] | None = None
    if changed_files:
        normalized_changed = {
            _normalize_suspect_path(p) for p in changed_files if _normalize_suspect_path(p)
        }
        if normalized_changed:
            changed_set = normalized_changed

    candidates: list[tuple[int, str]] = []
    for pattern in (_TRACEBACK_FILE_RE, _PYTEST_PATH_RE, _DIAG_PATH_RE):
        for match in pattern.finditer(text):
            norm = _normalize_suspect_path(match.group(1))
            if norm:
                candidates.append((match.start(1), norm))

    url_masked = _URL_RE.sub(lambda m: " " * (m.end() - m.start()), text)
    for match in _GENERIC_PATH_RE.finditer(url_masked):
        norm = _normalize_suspect_path(match.group(1))
        if norm:
            candidates.append((match.start(1), norm))

    candidates.sort(key=lambda item: item[0])
    unique_files: list[str] = []
    seen: set[str] = set()
    for _, path_str in candidates:
        if path_str in seen:
            continue
        if not _is_allowed_suspect_path(
            path_str, repo_root=root, enforce_repo_exists=enforce_repo_exists
        ):
            continue
        if changed_set is not None and path_str not in changed_set:
            continue
        seen.add(path_str)
        unique_files.append(path_str)

    if max_files is None:
        return unique_files, 0
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 0:
        raise ValueError(f"max_files must be a non-negative int or None, got {max_files!r}")
    bounded = unique_files[:max_files]
    truncated_count = max(0, len(unique_files) - max_files)
    return bounded, truncated_count


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 4)
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(sorted_vals[lo], 4)
    frac = rank - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 4)


def _summarize_durations(durations: list[float]) -> dict[str, Any]:
    if not durations:
        return {
            "resolved_count": 0,
            "mean_time_to_green_sec": None,
            "p50_sec": None,
            "p95_sec": None,
        }
    ordered = sorted(durations)
    mean_val = round(sum(ordered) / len(ordered), 4)
    return {
        "resolved_count": len(ordered),
        "mean_time_to_green_sec": mean_val,
        "p50_sec": _percentile(ordered, 50.0),
        "p95_sec": _percentile(ordered, 95.0),
    }


def compute_mttg_metrics(
    mttg_history: Sequence[dict[str, Any]],
    open_incidents: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute Mean-Time-To-Green (MTTG) summary metrics overall and by category."""
    all_durations: list[float] = []
    by_cat_durations: dict[str, list[float]] = {}

    for entry in mttg_history:
        if not isinstance(entry, Mapping):
            continue
        raw_ttg = entry.get("time_to_green_sec")
        if isinstance(raw_ttg, bool) or not isinstance(raw_ttg, (int, float)):
            continue
        ttg = float(raw_ttg)
        if not math.isfinite(ttg) or ttg < 0.0:
            continue
        all_durations.append(ttg)
        category = str(entry.get("deterministic_category") or "test_regression")
        by_cat_durations.setdefault(category, []).append(ttg)

    overall = _summarize_durations(all_durations)
    by_category = {
        cat: _summarize_durations(vals)
        for cat, vals in sorted(by_cat_durations.items())
    }
    return {
        "resolved_count": overall["resolved_count"],
        "open_incidents_count": len(open_incidents),
        "mean_time_to_green_sec": overall["mean_time_to_green_sec"],
        "p50_sec": overall["p50_sec"],
        "p95_sec": overall["p95_sec"],
        "by_category": by_category,
    }


def _check_status_token(check: Any) -> str:
    """Return normalized uppercase check status/conclusion token, or '' if malformed."""
    if not isinstance(check, Mapping):
        return ""
    return str(check.get("conclusion") or check.get("state") or check.get("status") or "").strip().upper()


def _pr_has_policy_review_label(pr: Mapping[str, Any]) -> bool:
    """Return True if the PR carries the maintainer ``policy-change-reviewed`` label."""
    labels = pr.get("labels")
    if not isinstance(labels, Sequence) or isinstance(labels, (str, bytes)):
        return False
    target = _POLICY_REVIEW_LABEL.lower()
    for item in labels:
        if isinstance(item, str) and item.strip().lower() == target:
            return True
        if isinstance(item, Mapping):
            name = str(item.get("name") or "").strip().lower()
            if name == target:
                return True
    return False


def _is_held_immutable_rail_check(check: Mapping[str, Any]) -> bool:
    """Return True when a failing check is a held-rail policy gate check."""
    parts: list[str] = []
    for key in ("name", "context", "description", "title", "summary", "message"):
        val = check.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    output_node = check.get("output")
    if isinstance(output_node, str) and output_node.strip():
        parts.append(output_node)
    elif isinstance(output_node, Mapping):
        for key in ("title", "summary", "text"):
            val = output_node.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    annotations = check.get("annotations")
    if isinstance(annotations, list):
        for ann in annotations:
            if isinstance(ann, str) and ann.strip():
                parts.append(ann)
            elif isinstance(ann, Mapping):
                for key in ("message", "title", "raw_details"):
                    val = ann.get(key)
                    if isinstance(val, str) and val.strip():
                        parts.append(val)
    haystack = "\n".join(parts).lower()
    return any(tok in haystack for tok in _HELD_IMMUTABLE_RAIL_TOKENS)


def _pr_touches_immutable_rail(changed_files: Sequence[str] | None) -> bool:
    """Return True if any changed PR file matches ``IMMUTABLE_EXACT_FILES`` or ``IMMUTABLE_PREFIXES``."""
    if not changed_files:
        return False
    try:
        from fractalpus.rsi.immutable_rails import (
            IMMUTABLE_EXACT_FILES,
            IMMUTABLE_PREFIXES,
        )
    except (ImportError, AttributeError, OSError):
        return False
    exact_lower = {p.lower().replace("\\", "/") for p in IMMUTABLE_EXACT_FILES}
    prefixes_lower = tuple(p.lower().replace("\\", "/") for p in IMMUTABLE_PREFIXES)
    for raw in changed_files:
        norm = _normalize_suspect_path(str(raw)).lower()
        if not norm:
            continue
        if norm in exact_lower or any(norm.startswith(prefix) for prefix in prefixes_lower):
            return True
    return False


def _has_unrelated_code_failure(log_text: str) -> bool:
    """Return True if a failed CI log contains an unrelated code/test/lint/guard failure."""
    if not log_text or not log_text.strip():
        return False
    return bool(_UNRELATED_CODE_FAILURE_RE.search(log_text))


def _is_held_immutable_rail_log(log_text: str) -> bool:
    """Return True when a failed job log reports an immutable-rail policy block."""
    if not log_text or not log_text.strip():
        return False
    lower = log_text.lower()
    return any(tok in lower for tok in _HELD_IMMUTABLE_RAIL_LOG_TOKENS)


def extract_run_and_job_ids(details_url: str) -> tuple[str | None, str | None]:
    """Extract GitHub Actions ``(run_id, job_id)`` from a check ``detailsUrl``."""
    m = _RUN_JOB_RE.search(details_url or "")
    if m:
        return m.group(1), m.group(2)
    m2 = _RUN_ONLY_RE.search(details_url or "")
    if m2:
        return m2.group(1), None
    return None, None


def _extract_jev_family_choice(answer: Any) -> str | None:
    """Extract the chosen CI failure family from a ``JevDecision.answer`` payload."""
    if not isinstance(answer, Mapping):
        return None
    answers_node = answer.get("answers")
    if answers_node is None:
        answers_node = answer

    entry: Any = None
    if isinstance(answers_node, Mapping):
        entry = answers_node.get("family")
    elif isinstance(answers_node, Sequence) and not isinstance(answers_node, (str, bytes)):
        for item in answers_node:
            if isinstance(item, Mapping) and str(item.get("id") or "") == "family":
                entry = item
                break

    pick: Any = None
    if isinstance(entry, str):
        pick = entry
    elif isinstance(entry, Mapping):
        if "choice" in entry:
            pick = entry["choice"]
        elif "answer" in entry:
            pick = entry["answer"]
        elif isinstance(entry.get("probabilities"), Mapping) and entry["probabilities"]:
            numeric_probs = [
                (str(k).strip(), float(v))
                for k, v in entry["probabilities"].items()
                if isinstance(v, (int, float))
                and not isinstance(v, bool)
                and math.isfinite(float(v))
                and float(v) >= 0.0
                and str(k).strip() in FAILURE_FAMILIES
            ]
            if numeric_probs:
                pick = max(numeric_probs, key=lambda kv: kv[1])[0]

    if isinstance(pick, str):
        candidate = pick.strip()
        if candidate in FAILURE_FAMILIES:
            return candidate
    return None


def _is_accepted_dispatch_entry(entry: Any) -> bool:
    """Return True only for persisted dispatch records whose launch actually succeeded."""
    if not isinstance(entry, Mapping):
        return False
    if "launch_accepted" in entry and entry.get("launch_accepted") is not True:
        return False
    if "returncode" not in entry:
        return False
    rc = entry.get("returncode")
    return not isinstance(rc, bool) and rc == 0


def _emit_ci_triage_decision_effect(
    *,
    before: str,
    after: str,
    changed: bool,
    receipt_id: str,
    check_name: str,
    ops_dir: Path | None = None,
) -> None:
    """Record a fail-open DecisionEffectV1 receipt when Jev classification runs."""
    if ops_dir is None:
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return
    organ_id = "fractalpus.autopilot.ci_triage_v2"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": "autopilot.ci_triage_v2.dispatch",
        "activation_mechanism": "fractalpus.autopilot.ci_triage_v2:classify_failure",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        record_organ_activation(
            organ_id,
            phase="ci_triage:jev_classify",
            invoked=True,
            effective=bool(changed),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"check_name": check_name, "before": before, "after": after},
            ops_dir=ops_dir,
        )
    except Exception:
        pass


def _sanitize_sniper_files(
    suspect_files: Sequence[str],
    *,
    max_files: int | None = None,
    repo_root: Path | None = None,
    changed_files: Sequence[str] | None = None,
) -> list[str]:
    """Sanitize suspect paths into valid deduplicated repo-relative POSIX paths."""
    cleaned: list[str] = []
    seen: set[str] = set()
    limit: int | None = max(1, int(max_files)) if max_files is not None else None
    root = Path(repo_root).resolve() if repo_root is not None else None
    enforce_repo_exists = bool(root is not None and (root / ".git").exists())
    changed_set: set[str] | None = None
    if changed_files:
        normalized_changed = {
            _normalize_suspect_path(p) for p in changed_files if _normalize_suspect_path(p)
        }
        if normalized_changed:
            changed_set = normalized_changed

    for raw_path in suspect_files:
        norm = str(raw_path).strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.rstrip("/")
        if not norm or norm.lower() in seen:
            continue
        if not _is_allowed_suspect_path(
            norm, repo_root=root, enforce_repo_exists=enforce_repo_exists
        ):
            continue
        if changed_set is not None and norm not in changed_set:
            continue
        seen.add(norm.lower())
        cleaned.append(norm)
        if limit is not None and len(cleaned) >= limit:
            break
    return cleaned or ["README.md"]


def resolve_live_l0_cid(repo_root: Path | str) -> str:
    """Resolve the active ``@l0`` conversation_id from ``.ops/bus_directory.json`` (fail-open)."""
    dir_path = Path(repo_root).resolve() / ".ops" / "bus_directory.json"
    data = _read_json(dir_path, {})
    if not isinstance(data, dict):
        return ""
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return ""
    l0_entry = entries.get("@l0")
    if not isinstance(l0_entry, dict):
        return ""
    return str(l0_entry.get("conversation_id") or "").strip()


def build_ci_triage_sniper_cmd(
    *,
    pr_number: Any,
    head_sha: str,
    check_name: str,
    brief_md_path: Path,
    repo_root: Path,
    worktree: str | None = None,
    suspect_files: Sequence[str] = (),
    parent_cid: str = "",
    changed_files: Sequence[str] | None = None,
) -> list[str]:
    """Build a parser-valid ``fractalpus bus launch-sniper`` argv matching ``rescue.py``."""
    safe_sha = re.sub(r"[^A-Za-z0-9_.-]+", "", str(head_sha)[:12]) or "unknown"
    safe_pr = re.sub(r"[^A-Za-z0-9_.-]+", "", str(pr_number)) or "0"
    slot = f"ci-triage-pr-{safe_pr}-{safe_sha}"[:48]
    title = f"[CI-TRIAGE-SNIPER] PR #{pr_number} ({check_name})"
    target_root = str(worktree) if worktree else str(repo_root)
    sniper_files = _sanitize_sniper_files(
        suspect_files,
        max_files=None,
        repo_root=repo_root,
        changed_files=changed_files,
    )

    cmd = [
        "fractalpus",
        "bus",
        "launch-sniper",
        "--level",
        "L3",
        "--tags",
        "l3,sniper",
        "--slot",
        slot,
        "--title",
        title,
        "--brief-file",
        str(brief_md_path),
        "--repo-root",
        target_root,
    ]
    for sf in sniper_files:
        cmd.extend(["--sniper-file", sf])
    cmd.append("--no-gh-issue")
    clean_parent = str(parent_cid or "").strip()
    if clean_parent:
        cmd.extend(["--parent-cid", clean_parent])
    return cmd


def _is_zero_step_or_billing_failure(
    log_text: str,
    *,
    check_name: str = "",
    check: Mapping[str, Any] | None = None,
) -> bool:
    """Return True for zero-step job failures or GitHub Actions billing/spending/quota blockers."""
    extra_parts: list[str] = []
    if isinstance(check, Mapping):
        runner_id = check.get("runner_id")
        steps = check.get("steps")
        if isinstance(runner_id, int) and not isinstance(runner_id, bool) and runner_id == 0:
            return True
        if isinstance(steps, list) and len(steps) == 0:
            return True
        annotations = check.get("annotations")
        if isinstance(annotations, list):
            for ann in annotations:
                if isinstance(ann, str) and ann.strip():
                    extra_parts.append(ann)
                elif isinstance(ann, Mapping):
                    for key in ("message", "title", "raw_details"):
                        val = ann.get(key)
                        if isinstance(val, str) and val.strip():
                            extra_parts.append(val)
        for key in ("message", "summary"):
            val = check.get(key)
            if isinstance(val, str) and val.strip():
                extra_parts.append(val)
        output_node = check.get("output")
        if isinstance(output_node, str) and output_node.strip():
            extra_parts.append(output_node)
        elif isinstance(output_node, Mapping):
            for key in ("title", "summary", "text"):
                val = output_node.get(key)
                if isinstance(val, str) and val.strip():
                    extra_parts.append(val)
    extra_text = "\n".join(extra_parts)
    haystack = f"{check_name or ''}\n{log_text or ''}\n{extra_text}".lower()
    if any(tok in haystack for tok in _BILLING_QUOTA_TOKENS):
        return True
    if _ZERO_STEP_LOG_RE.search(haystack):
        return True
    return False


def classify_failure(
    log_text: str,
    *,
    check_name: str = "",
    use_jev: bool = True,
    ops_dir: Path | None = None,
    check: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure log into canonical failure family and deterministic category.

    Runs deterministic pattern matching first, with optional hosted Jev
    verification via ``fractalpus.jev_adapter`` when ``JEV_API_KEY`` is set.
    External billing/quota/zero-step failures short-circuit before Jev so
    they never spawn code-fix snipers.
    """
    safe_log = log_text if isinstance(log_text, str) else ""
    safe_check_name = check_name if isinstance(check_name, str) else ""
    haystack = f"{safe_check_name}\n{safe_log}".lower()

    if _is_zero_step_or_billing_failure(safe_log, check_name=safe_check_name, check=check):
        return {
            "classification": "EXTERNAL_INFRA_BLOCK",
            "spawn_sniper": False,
            "family": "infra_billing_or_quota",
            "deterministic_category": "infra_billing_or_quota",
            "directive": _FAMILY_DIRECTIVES["infra_billing_or_quota"],
            "used_jev": False,
        }

    check_token = _check_status_token(check)
    if not safe_log.strip() and (check_token == "TIMED_OUT" or "timed out" in safe_check_name.lower()):
        return {
            "classification": "infra_flake",
            "spawn_sniper": True,
            "family": "infra_flake",
            "deterministic_category": "infra_flake",
            "directive": "Check timed out with no diagnostic log; confirm transient runner timeout or rerun failed job.",
            "used_jev": False,
            "missing_log": True,
        }

    has_typecheck_marker = any(
        tok in haystack for tok in ("mypy", "pyright", "type check", "typecheck")
    ) or bool(_TSC_TOKEN_RE.search(haystack)) or bool(_TYPE_INCOMPAT_ARG_RE.search(haystack))

    if any(
        tok in haystack
        for tok in (
            "merge conflict",
            "conflict (content)",
            "<<<<<<< head",
            "automatic merge failed",
        )
    ):
        deterministic_category = "merge_conflict"
        family = "merge_conflict"
        directive = "Rebase or merge origin/main into the PR branch and resolve all conflict markers."
    elif any(
        tok in haystack
        for tok in (
            "jev_api_key",
            "api_key not set",
            "missing environment variable",
            "unkeyed ci",
            "secret is not set",
            "missing required env",
        )
    ):
        deterministic_category = "missing_env"
        family = "missing_env_unkeyed_ci"
        directive = "Ensure tests/code gracefully skip or fall back when optional secrets are absent in unkeyed CI."
    elif any(
        tok in haystack
        for tok in (
            "importerror",
            "modulenotfounderror",
            "cannot import name",
            "circular import",
            "no module named",
        )
    ):
        deterministic_category = "import"
        family = "isolated_test_failure"
        directive = "Fix the broken import path, missing dependency, or circular import and re-run affected tests."
    elif (
        any(
            tok in haystack
            for tok in (
                "mypy",
                "pyright",
                "error: incompatible types",
                "incompatible return value type",
            )
        )
        or bool(_TSC_TOKEN_RE.search(haystack))
        or bool(_TS_ERROR_RE.search(haystack))
        or ("typeerror" in haystack and has_typecheck_marker)
    ):
        deterministic_category = "type"
        family = "static_lint_or_guard"
        directive = "Fix the reported static type-check error and re-verify with the type checker locally."
    elif any(
        tok in haystack
        for tok in (
            "ruff",
            "flake8",
            "black",
            "formatting check failed",
            "anti_theater_guard",
            "check_public_hygiene",
            "lint",
            "syntaxerror",
        )
    ) or bool(_LINT_CODE_RE.search(haystack)):
        deterministic_category = "lint"
        family = "static_lint_or_guard"
        directive = "Fix the reported lint, formatting, hygiene, or anti-theater guard violation and re-verify locally."
    elif any(
        tok in haystack
        for tok in (
            "502 bad gateway",
            "503 service unavailable",
            "connection timed out",
            "runner lost communication",
            "rate limit exceeded",
            "econnreset",
            "tls handshake timeout",
        )
    ):
        deterministic_category = "infra_flake"
        family = "infra_flake"
        directive = "Confirm transient CI runner/network flake; rerun failed job if no code regression exists."
    else:
        deterministic_category = "test_regression"
        family = "isolated_test_failure"
        directive = "Reproduce the failing pytest/test case locally, fix the root cause, and push a clean commit."

    used_jev = False
    deterministic_family = family
    if use_jev and (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY")):
        try:
            from fractalpus import jev_adapter

            state = {
                "task": "ci_failure_classification",
                "check_name": check_name,
                "deterministic_family": deterministic_family,
                "deterministic_category": deterministic_category,
                "log_tail": log_text[-1500:],
            }
            questions = [
                {
                    "id": "family",
                    "type": "choice",
                    "criteria": dict(FAILURE_FAMILY_CRITERIA),
                    "instructions": (
                        "Select the most accurate root-cause failure family for this CI log."
                    ),
                }
            ]
            decision = jev_adapter.ask_pack(
                state,
                questions,
                model=jev_adapter.DEFAULT_MODEL,
                caller_scope="fractalpus.autopilot.ci_triage_v2",
                emit_receipt=True,
            )
            if getattr(decision, "status", None) == "ok":
                jev_family = _extract_jev_family_choice(getattr(decision, "answer", None))
                if jev_family in FAILURE_FAMILIES:
                    jev_changed = jev_family != family
                    if jev_changed:
                        family = jev_family
                        directive = _FAMILY_DIRECTIVES.get(family, directive)
                    used_jev = True
                    _emit_ci_triage_decision_effect(
                        before=deterministic_family,
                        after=family,
                        changed=jev_changed,
                        receipt_id=str(
                            getattr(decision, "call_id", None) or f"jev:{check_name or 'ci'}"
                        ),
                        check_name=check_name,
                        ops_dir=ops_dir,
                    )
        except Exception:
            used_jev = False

    return {
        "classification": (
            "EXTERNAL_INFRA_BLOCK" if family == "infra_billing_or_quota" else family
        ),
        "spawn_sniper": family != "infra_billing_or_quota",
        "family": family,
        "deterministic_category": deterministic_category,
        "directive": directive,
        "used_jev": used_jev,
    }


@dataclass
class CITriageSniperV2:
    """Polls failing open PR checks and dispatches 1-hop triage snipers (deduped per SHA)."""

    repo_root: Path = field(default_factory=lambda: Path.cwd().resolve())
    state_path: Path | None = None
    events_path: Path | None = None
    interval: int = 30
    dry_run: bool = False
    use_jev: bool = True
    log_tail_chars: int = 3500
    deadline_sec: float = 20.0
    include_drafts: bool = False
    billing_alert_cooldown_sec: float = BILLING_QUOTA_ALERT_COOLDOWN_SEC
    governor: Any = None
    subprocess_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    comms_emitter: Callable[..., dict[str, Any]] | None = None
    clock: Callable[[], float] = _now_ts

    def __post_init__(self) -> None:
        if isinstance(self.interval, bool) or not isinstance(self.interval, int) or self.interval <= 0:
            raise ValueError(f"interval must be a positive int, got {self.interval!r}")
        if (
            isinstance(self.log_tail_chars, bool)
            or not isinstance(self.log_tail_chars, int)
            or self.log_tail_chars <= 0
        ):
            raise ValueError(f"log_tail_chars must be a positive int, got {self.log_tail_chars!r}")
        if (
            isinstance(self.deadline_sec, bool)
            or not isinstance(self.deadline_sec, (int, float))
            or not math.isfinite(float(self.deadline_sec))
            or float(self.deadline_sec) <= 0.0
        ):
            raise ValueError(f"deadline_sec must be a positive finite float, got {self.deadline_sec!r}")
        if (
            isinstance(self.billing_alert_cooldown_sec, bool)
            or not isinstance(self.billing_alert_cooldown_sec, (int, float))
            or not math.isfinite(float(self.billing_alert_cooldown_sec))
            or float(self.billing_alert_cooldown_sec) < 0.0
        ):
            raise ValueError(
                "billing_alert_cooldown_sec must be a non-negative finite float, "
                f"got {self.billing_alert_cooldown_sec!r}"
            )
        self.deadline_sec = float(self.deadline_sec)
        self.billing_alert_cooldown_sec = float(self.billing_alert_cooldown_sec)
        self.repo_root = Path(self.repo_root).resolve()
        if self.state_path is None:
            self.state_path = self.repo_root / ".ops" / "autopilot" / "ci_triage_state.json"
        else:
            self.state_path = Path(self.state_path)
        if self.events_path is None:
            self.events_path = self.repo_root / ".ops" / "autopilot" / "ci_triage_events.jsonl"
        else:
            self.events_path = Path(self.events_path)
        if self.subprocess_runner is None:
            self.subprocess_runner = self._default_run_cmd

    def _default_run_cmd(
        self,
        cmd: list[str],
        *,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = max(1.0, min(8.0, float(timeout))) if timeout is not None else 8.0
        try:
            return subprocess.run(
                cmd,
                **windows_silent_subprocess_kwargs(),
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, stdout="", stderr="timeout")

    def _is_default_runner(self) -> bool:
        return (
            getattr(self.subprocess_runner, "__func__", None)
            is getattr(type(self), "_default_run_cmd", None)
        )

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if self._is_default_runner():
            return self._default_run_cmd(cmd, timeout=timeout)
        assert self.subprocess_runner is not None
        return self.subprocess_runner(cmd)

    def _launch_sniper_cmd(self, cmd: list[str]) -> int:
        """Dispatch sniper command; detached/non-blocking for default runner, sync for test runners."""
        if self._is_default_runner():
            try:
                subprocess.Popen(
                    cmd,
                    cwd=str(self.repo_root),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **windows_silent_subprocess_kwargs(),
                )
                return 0
            except Exception:
                return 1
        assert self.subprocess_runner is not None
        return self.subprocess_runner(cmd).returncode

    def _list_worktree_porcelain(self, *, timeout: float | None = None) -> str:
        proc = self._run_subprocess(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"],
            timeout=timeout,
        )
        return proc.stdout if proc.returncode == 0 else ""

    def _find_worktree_for_branch(
        self,
        branch_name: str,
        *,
        expected_head_sha: str = "",
        porcelain_output: str | None = None,
    ) -> str | None:
        if not branch_name:
            return None
        raw = porcelain_output if porcelain_output is not None else self._list_worktree_porcelain()
        if not raw:
            return None
        current_wt: str | None = None
        current_head: str = ""
        target_ref = f"refs/heads/{branch_name}"
        want_sha = expected_head_sha.strip().lower()
        for line in raw.splitlines():
            if line.startswith("worktree "):
                current_wt = line.split(" ", 1)[1].strip()
                current_head = ""
            elif line.startswith("HEAD "):
                current_head = line.split(" ", 1)[1].strip().lower()
            elif line.startswith("branch ") and line.split(" ", 1)[1].strip() == target_ref:
                if want_sha and current_head and not (
                    current_head.startswith(want_sha) or want_sha.startswith(current_head)
                ):
                    continue
                return current_wt
        return None

    def _evaluate_spawn_governor(self) -> dict[str, Any]:
        """Evaluate host RAM/CPU/429 backpressure before dispatching a CI-fix sniper."""
        if self.governor is not None and callable(getattr(self.governor, "evaluate", None)):
            try:
                res = self.governor.evaluate()
                if isinstance(res, dict):
                    return res
            except Exception as exc:
                return {"can_spawn": True, "reason": f"governor_error:{type(exc).__name__}"}
        if not self._is_default_runner():
            return {"can_spawn": True, "reason": "no_governor_injected"}
        try:
            from fractalpus.autopilot.heartbeat_cells.governor import DynamicResourceGovernor

            res = DynamicResourceGovernor(repo_root=self.repo_root).evaluate()
            return res if isinstance(res, dict) else {"can_spawn": True, "reason": "invalid_governor"}
        except Exception as exc:
            return {"can_spawn": True, "reason": f"governor_unavailable:{type(exc).__name__}"}

    def _fetch_open_prs(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        proc = self._run_subprocess(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,headRefName,headRefOid,statusCheckRollup,url,title,files,isDraft,labels",
            ],
            timeout=timeout,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        try:
            data = json.loads(proc.stdout)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    @staticmethod
    def _extract_pr_changed_files(pr: Mapping[str, Any]) -> list[str] | None:
        files_node = pr.get("files")
        if not isinstance(files_node, list):
            return None
        paths: list[str] = []
        for item in files_node:
            if isinstance(item, Mapping):
                p = _normalize_suspect_path(str(item.get("path") or ""))
                if p:
                    paths.append(p)
        return paths or None

    def _fetch_failed_log(
        self,
        run_id: str | None,
        job_id: str | None,
        *,
        timeout: float | None = None,
    ) -> str:
        if not run_id:
            return ""
        cmd = ["gh", "run", "view", run_id]
        if job_id:
            cmd.extend(["--job", job_id])
        cmd.append("--log-failed")
        proc = self._run_subprocess(cmd, timeout=timeout)
        text = proc.stdout or proc.stderr or ""
        return text[-self.log_tail_chars :]

    def _emit(self, event: dict[str, Any]) -> None:
        record = {"ts": _utc_iso(self.clock()), **event}
        _append_jsonl(self.events_path, record)  # type: ignore[arg-type]

    def _record_merkle(self, payload: dict[str, Any]) -> None:
        """Lazy, fail-open Merkle provenance recording for CI triage actions."""
        try:
            from fractalpus.merkle_provenance import MerkleProvenanceLedger

            ledger = MerkleProvenanceLedger(self.repo_root / ".ops" / "merkle_provenance.jsonl")
            ledger.record_action("custom", "autopilot.ci_triage_v2", payload)
        except Exception:
            pass

    def _brief_paths(self, pr_number: Any, head_sha: str) -> tuple[Path, Path]:
        safe_sha = re.sub(r"[^A-Za-z0-9_.-]+", "", head_sha[:12]) or "unknown"
        brief_dir = self.repo_root / ".ops" / "autopilot" / "ci_triage_briefs"
        stem = f"pr_{pr_number}_{safe_sha}"
        return brief_dir / f"{stem}.md", brief_dir / f"{stem}.json"

    def _write_sniper_brief(
        self,
        *,
        brief_md_path: Path,
        brief_json_path: Path,
        payload: dict[str, Any],
    ) -> None:
        _write_json_atomic(brief_json_path, payload)
        suspect_files: list[str] = payload["suspect_files"]
        truncated = int(payload["truncated_suspect_files_count"])
        suspect_lines = [f"- `{path_item}`" for path_item in suspect_files] or ["- *(none detected)*"]
        if truncated > 0:
            suspect_lines.append(
                f"- *(+{truncated} additional suspect file(s) omitted)*"
            )
        md_lines = [
            f"# CI Triage Sniper Brief — PR #{payload['pr_number']} (`{payload['head_sha'][:12]}`)",
            "",
            f"- **Branch:** `{payload['branch']}`",
            f"- **Check:** `{payload['check_name']}`",
            f"- **Family:** `{payload['family']}`",
            f"- **Deterministic Category:** `{payload['deterministic_category']}`",
            f"- **Worktree:** `{payload['worktree'] or 'unknown'}`",
            f"- **Created At:** `{payload['created_at']}`",
            "",
            "## Directive",
            payload["directive"],
            "",
            "## Bounded Suspect Files",
            *suspect_lines,
            "",
            "## Log Excerpt",
            "```text",
            payload["log_excerpt"],
            "```",
            "",
        ]
        _write_text_atomic(brief_md_path, "\n".join(md_lines))

    def _emit_comms_alerts(
        self,
        *,
        pr_number: Any,
        head_sha: str,
        branch: str,
        check_name: str,
        family: str,
        deterministic_category: str,
        brief_path: str,
        suspect_files: list[str],
        targets: Sequence[str] = _COMMS_ALERT_TARGETS,
        event_type: str = "CI_HEAL_SNIPER",
        message_override: str | None = None,
        idempotency_prefix: str = "ci-heal",
    ) -> list[dict[str, Any]]:
        emitter = self.comms_emitter
        if emitter is None:
            try:
                from fractalpus.comms.router import send_comms_message

                emitter = send_comms_message
            except Exception as exc:
                return [
                    {
                        "ok": False,
                        "to": target,
                        "error": f"comms_router_unavailable: {exc}",
                    }
                    for target in targets
                ]

        ops_dir = self.repo_root / ".ops"
        comms_payload = {
            "event_type": event_type,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "deterministic_category": deterministic_category,
            "family": family,
            "brief_path": brief_path,
            "suspect_files": suspect_files,
        }
        message = message_override or (
            f"CI triage sniper dispatched for PR #{pr_number} ({branch} @ {head_sha[:12]}): "
            f"check='{check_name}' category={deterministic_category} family={family} "
            f"brief={brief_path}"
        )
        receipts: list[dict[str, Any]] = []
        for target in targets:
            try:
                raw = emitter(
                    target,
                    kind="BLOCKED",
                    message=message,
                    payload=comms_payload,
                    sender_role="ci_triage_v2",
                    idempotency_key=f"{idempotency_prefix}:{pr_number}:{head_sha}:{target}",
                    ops_dir=ops_dir,
                )
                if isinstance(raw, dict):
                    receipt = {"to": target, **raw}
                else:
                    receipt = {"to": target, "ok": bool(raw)}
            except Exception as exc:
                receipt = {"to": target, "ok": False, "error": str(exc)}
            receipts.append(receipt)
        return receipts

    def run_once(self, *, deadline_sec: float | None = None) -> dict[str, Any]:
        """Scan open PRs once, dispatch <=1 sniper per (pr_number, head_sha), and update MTTG."""
        assert self.state_path is not None
        assert self.subprocess_runner is not None

        lock_ctx = (
            contextlib.nullcontext()
            if self.dry_run
            else file_lock(self.state_path, timeout_s=30.0)
        )
        with lock_ctx:
            return self._run_once_locked(deadline_sec=deadline_sec)

    def _run_once_locked(self, *, deadline_sec: float | None = None) -> dict[str, Any]:
        assert self.state_path is not None
        assert self.subprocess_runner is not None

        t0 = time.monotonic()
        raw_deadline = self.deadline_sec if deadline_sec is None else deadline_sec
        if (
            isinstance(raw_deadline, bool)
            or not isinstance(raw_deadline, (int, float))
            or not math.isfinite(float(raw_deadline))
            or float(raw_deadline) <= 0.0
        ):
            raise ValueError(f"deadline_sec must be a positive finite float, got {raw_deadline!r}")
        effective_deadline = max(0.05, float(raw_deadline))
        deadline_mono = t0 + effective_deadline
        reserve = min(1.5, effective_deadline * 0.25)

        def _remaining() -> float:
            return max(0.0, deadline_mono - time.monotonic())

        def _per_cmd_timeout() -> float:
            return max(1.0, min(8.0, _remaining()))

        now = self.clock()
        effect_ops_dir: Path | None = None if self.dry_run else (self.repo_root / ".ops")
        state: dict[str, Any] = _read_json(
            self.state_path,
            {"dispatched": {}, "open_incidents": {}, "mttg_history": [], "infra_alerts": {}},
        )
        dispatched: dict[str, Any] = state.setdefault("dispatched", {})
        open_incidents: dict[str, Any] = state.setdefault("open_incidents", {})
        mttg_history: list[dict[str, Any]] = state.setdefault("mttg_history", [])
        infra_alerts: dict[str, Any] = state.setdefault("infra_alerts", {})
        prs = self._fetch_open_prs(timeout=_per_cmd_timeout())
        actions: list[dict[str, Any]] = []
        processed_prs: list[Any] = []
        deferred_prs: list[Any] = []
        skipped_draft_prs: list[Any] = []
        draft_pr_keys: set[str] = set()
        budget_exhausted = False
        open_pr_map: dict[str, dict[str, Any]] = {}
        live_l0_cid = resolve_live_l0_cid(self.repo_root)
        worktree_porcelain_cache: str | None = None
        governor_snapshot: dict[str, Any] | None = None

        # Pre-collect failing PRs that need log fetches so we can parallelize `gh run view`.
        failing_candidates: list[tuple[dict[str, Any], dict[str, Any], str, str, str, bool]] = []
        log_keys_to_fetch: dict[tuple[str | None, str | None], None] = {}
        for pr in prs:
            pr_number = pr.get("number")
            if not self.include_drafts and bool(pr.get("isDraft")):
                if pr_number is not None:
                    skipped_draft_prs.append(pr_number)
                    draft_pr_keys.add(str(pr_number))
                    self._emit(
                        {
                            "action": "skip_draft_pr",
                            "pr_number": pr_number,
                            "head_sha": str(pr.get("headRefOid") or "").strip(),
                            "dry_run": self.dry_run,
                        }
                    )
                continue
            head_sha = str(pr.get("headRefOid") or "").strip()
            branch = str(pr.get("headRefName") or "").strip()
            checks = pr.get("statusCheckRollup") or []
            if not pr_number or not head_sha or not isinstance(checks, list):
                continue

            pr_key = str(pr_number)
            open_pr_map[pr_key] = {
                "pr_number": pr_number,
                "head_sha": head_sha,
                "checks": checks,
            }

            failing_checks = [
                c
                for c in checks
                if isinstance(c, dict) and _check_status_token(c) in _FAILING_CHECK_STATES
            ]
            if not failing_checks:
                continue

            if not _pr_has_policy_review_label(pr):
                non_held_failures = [
                    c for c in failing_checks if not _is_held_immutable_rail_check(c)
                ]
                if not non_held_failures:
                    held_names = [
                        str(c.get("name") or c.get("context") or "immutable_rail_modified")
                        for c in failing_checks
                    ]
                    skip_event = {
                        "action": "skip_held_immutable_rail",
                        "reason": "immutable_rail_modified_awaiting_policy_review",
                        "required_label": _POLICY_REVIEW_LABEL,
                        "spawn_sniper": False,
                        "sniper_skipped": True,
                        "launch_accepted": False,
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": held_names[0],
                        "held_checks": held_names,
                        "dry_run": self.dry_run,
                    }
                    self._emit(skip_event)
                    actions.append(skip_event)
                    processed_prs.append(pr_number)
                    continue
                first_fail = non_held_failures[0]
            else:
                first_fail = failing_checks[0]
            dedupe_key = f"{pr_number}:{head_sha}"
            already_dispatched = (
                dedupe_key in dispatched
                and _is_accepted_dispatch_entry(dispatched.get(dedupe_key))
            )
            failing_candidates.append(
                (pr, first_fail, pr_key, head_sha, branch, already_dispatched)
            )
            if not already_dispatched or pr_key not in open_incidents:
                details_url = str(first_fail.get("detailsUrl") or first_fail.get("targetUrl") or "")
                run_id, job_id = extract_run_and_job_ids(details_url)
                if run_id:
                    log_keys_to_fetch[(run_id, job_id)] = None

        fetched_logs: dict[tuple[str | None, str | None], str] = {}
        deferred_log_keys: set[tuple[str | None, str | None]] = set()
        if log_keys_to_fetch:
            fetch_wait = max(0.0, (deadline_mono - reserve) - time.monotonic())
            if fetch_wait <= 0.0:
                budget_exhausted = True
                deferred_log_keys.update(log_keys_to_fetch.keys())
            else:
                pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=max(1, len(log_keys_to_fetch))
                )
                per_call_timeout = _per_cmd_timeout()
                fut_map = {
                    pool.submit(
                        self._fetch_failed_log,
                        k[0],
                        k[1],
                        timeout=per_call_timeout,
                    ): k
                    for k in log_keys_to_fetch
                }
                done, not_done = concurrent.futures.wait(
                    fut_map.keys(),
                    timeout=fetch_wait,
                )
                for fut in done:
                    key = fut_map[fut]
                    try:
                        fetched_logs[key] = fut.result()
                    except Exception:
                        fetched_logs[key] = ""
                if not_done:
                    budget_exhausted = True
                    for fut in not_done:
                        fut.cancel()
                        deferred_log_keys.add(fut_map[fut])
                    pool.shutdown(wait=False, cancel_futures=True)
                else:
                    pool.shutdown(wait=True)

        for pr, first_fail, pr_key, head_sha, branch, already_dispatched in failing_candidates:
            pr_number = pr.get("number")
            check_name = str(first_fail.get("name") or first_fail.get("context") or "ci-check")
            dedupe_key = f"{pr_number}:{head_sha}"
            details_url = str(first_fail.get("detailsUrl") or first_fail.get("targetUrl") or "")
            run_id, job_id = extract_run_and_job_ids(details_url)
            log_key = (run_id, job_id) if run_id else None

            if log_key is not None and log_key in deferred_log_keys:
                budget_exhausted = True
                deferred_prs.append(pr_number)
                continue

            if _remaining() <= 0.0 or (
                _remaining() <= reserve and (log_key is None or log_key not in fetched_logs)
            ):
                budget_exhausted = True
                deferred_prs.append(pr_number)
                continue

            if already_dispatched:
                if pr_key not in open_incidents:
                    log_snippet = fetched_logs.get((run_id, job_id), "") if run_id else ""
                    classification = classify_failure(
                        log_snippet,
                        check_name=check_name,
                        use_jev=self.use_jev,
                        ops_dir=effect_ops_dir,
                        check=first_fail,
                    )
                    open_incidents[pr_key] = {
                        "pr_number": pr_number,
                        "first_failed_ts": now,
                        "first_head_sha": head_sha,
                        "deterministic_category": classification["deterministic_category"],
                        "family": classification["family"],
                        "check_name": check_name,
                    }
                processed_prs.append(pr_number)
                continue

            log_snippet = fetched_logs.get((run_id, job_id), "") if run_id else ""
            if not _pr_has_policy_review_label(pr):
                pr_checks = pr.get("statusCheckRollup") or []
                pr_failing = [
                    c
                    for c in pr_checks
                    if isinstance(c, dict) and _check_status_token(c) in _FAILING_CHECK_STATES
                ]
                non_held = [c for c in pr_failing if not _is_held_immutable_rail_check(c)]
                changed_files_check = self._extract_pr_changed_files(pr)
                touches_rail = _pr_touches_immutable_rail(changed_files_check)
                log_shows_rail = _is_held_immutable_rail_log(log_snippet)
                has_unrelated = _has_unrelated_code_failure(log_snippet)
                is_billing = _is_zero_step_or_billing_failure(
                    log_snippet, check_name=check_name, check=first_fail
                )
                if (
                    len(non_held) == 1
                    and not is_billing
                    and not has_unrelated
                    and (log_shows_rail or (touches_rail and bool(log_snippet.strip())))
                ):
                    held_names = [
                        str(c.get("name") or c.get("context") or "immutable_rail_modified")
                        for c in pr_failing
                    ]
                    skip_event = {
                        "action": "skip_held_immutable_rail",
                        "reason": "immutable_rail_modified_awaiting_policy_review",
                        "required_label": _POLICY_REVIEW_LABEL,
                        "detection_source": (
                            "failed_log" if log_shows_rail else "immutable_rail_changed_files"
                        ),
                        "spawn_sniper": False,
                        "sniper_skipped": True,
                        "launch_accepted": False,
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": check_name,
                        "held_checks": held_names,
                        "dry_run": self.dry_run,
                    }
                    self._emit(skip_event)
                    actions.append(skip_event)
                    processed_prs.append(pr_number)
                    continue

            classification = classify_failure(
                log_snippet,
                check_name=check_name,
                use_jev=self.use_jev,
                ops_dir=effect_ops_dir,
                check=first_fail,
            )
            if pr_key not in open_incidents:
                open_incidents[pr_key] = {
                    "pr_number": pr_number,
                    "first_failed_ts": now,
                    "first_head_sha": head_sha,
                    "deterministic_category": classification["deterministic_category"],
                    "family": classification["family"],
                    "check_name": check_name,
                }

            # External infra billing/spending-limit/runner-quota/zero-step blocker:
            # emit a rate-limited alert to @l0/@cos and NEVER spawn code-fix snipers.
            if (
                classification.get("spawn_sniper") is False
                or classification["family"] == "infra_billing_or_quota"
            ):
                alert_key = "infra_billing_or_quota"
                prev_alert = infra_alerts.get(alert_key)
                raw_prev_ts = prev_alert.get("last_alert_ts") if isinstance(prev_alert, dict) else None
                prev_ts = (
                    float(raw_prev_ts)
                    if not isinstance(raw_prev_ts, bool)
                    and isinstance(raw_prev_ts, (int, float))
                    and math.isfinite(float(raw_prev_ts))
                    else None
                )
                cooldown = max(0.0, float(self.billing_alert_cooldown_sec))
                within_cooldown = prev_ts is not None and (now - prev_ts) < cooldown
                alert_receipts: list[dict[str, Any]] = []
                if not within_cooldown:
                    alert_msg = (
                        f"[EXTERNAL CI BLOCKER: infra_billing_or_quota] PR #{pr_number} "
                        f"({branch} @ {head_sha[:12]}) check='{check_name}' failed due to "
                        "GitHub Actions billing/spending-limit/runner-quota or zero-step start failure. "
                        "Code-fix sniper dispatch suppressed."
                    )
                    if not self.dry_run:
                        alert_receipts = self._emit_comms_alerts(
                            pr_number=pr_number,
                            head_sha=head_sha,
                            branch=branch,
                            check_name=check_name,
                            family="infra_billing_or_quota",
                            deterministic_category="infra_billing_or_quota",
                            brief_path="",
                            suspect_files=[],
                            targets=_INFRA_BILLING_ALERT_TARGETS,
                            event_type="CI_INFRA_BILLING_OR_QUOTA",
                            message_override=alert_msg,
                            idempotency_prefix="ci-infra-billing",
                        )
                        infra_alerts[alert_key] = {
                            "last_alert_ts": now,
                            "pr_number": pr_number,
                            "head_sha": head_sha,
                            "check_name": check_name,
                            "alert_targets": list(_INFRA_BILLING_ALERT_TARGETS),
                            "alert_count": int(
                                prev_alert.get("alert_count", 0)
                                if isinstance(prev_alert, dict)
                                else 0
                            )
                            + 1,
                        }
                    infra_event = {
                        "action": "alert_infra_billing_or_quota",
                        "classification": "EXTERNAL_INFRA_BLOCK",
                        "spawn_sniper": False,
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": check_name,
                        "family": "infra_billing_or_quota",
                        "deterministic_category": "infra_billing_or_quota",
                        "alert_targets": list(_INFRA_BILLING_ALERT_TARGETS),
                        "comms_receipts": alert_receipts,
                        "sniper_skipped": True,
                        "launch_accepted": False,
                        "dry_run": self.dry_run,
                    }
                else:
                    infra_event = {
                        "action": "skip_infra_billing_or_quota_rate_limited",
                        "classification": "EXTERNAL_INFRA_BLOCK",
                        "spawn_sniper": False,
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": check_name,
                        "family": "infra_billing_or_quota",
                        "deterministic_category": "infra_billing_or_quota",
                        "sniper_skipped": True,
                        "launch_accepted": False,
                        "dry_run": self.dry_run,
                    }
                self._emit(infra_event)
                actions.append(infra_event)
                processed_prs.append(pr_number)
                continue

            # Honor RAM/CPU/429 spawn backpressure before dispatching code-fix snipers.
            if governor_snapshot is None:
                governor_snapshot = self._evaluate_spawn_governor()
            if not bool(governor_snapshot.get("can_spawn", True)):
                defer_event = {
                    "action": "defer_ci_triage_governor",
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                    "branch": branch,
                    "check_name": check_name,
                    "family": classification["family"],
                    "deterministic_category": classification["deterministic_category"],
                    "reason": str(governor_snapshot.get("reason") or "ram_below_headroom"),
                    "governor": dict(governor_snapshot),
                    "launch_accepted": False,
                    "dry_run": self.dry_run,
                }
                self._emit(defer_event)
                actions.append(defer_event)
                deferred_prs.append(pr_number)
                continue

            if worktree_porcelain_cache is None:
                worktree_porcelain_cache = self._list_worktree_porcelain(
                    timeout=_per_cmd_timeout()
                )
            worktree = self._find_worktree_for_branch(
                branch,
                expected_head_sha=head_sha,
                porcelain_output=worktree_porcelain_cache,
            )
            changed_files = self._extract_pr_changed_files(pr)
            suspect_files, truncated_count = extract_suspect_files(
                log_snippet,
                max_files=None,
                repo_root=self.repo_root,
                changed_files=changed_files,
            )
            brief_md_path, brief_json_path = self._brief_paths(pr_number, head_sha)
            log_excerpt = log_snippet[-1500:]
            brief_payload = {
                "pr_number": pr_number,
                "head_sha": head_sha,
                "branch": branch,
                "check_name": check_name,
                "family": classification["family"],
                "deterministic_category": classification["deterministic_category"],
                "directive": classification["directive"],
                "suspect_files": suspect_files,
                "truncated_suspect_files_count": truncated_count,
                "worktree": worktree,
                "log_excerpt": log_excerpt,
                "created_at": _utc_iso(now),
            }

            cmd = build_ci_triage_sniper_cmd(
                pr_number=pr_number,
                head_sha=head_sha,
                check_name=check_name,
                brief_md_path=brief_md_path,
                repo_root=self.repo_root,
                worktree=worktree,
                suspect_files=suspect_files,
                parent_cid=live_l0_cid,
                changed_files=changed_files,
            )

            rc = 0
            launch_accepted = False
            comms_receipts: list[dict[str, Any]] = []
            if not self.dry_run:
                self._write_sniper_brief(
                    brief_md_path=brief_md_path,
                    brief_json_path=brief_json_path,
                    payload=brief_payload,
                )
                rc = self._launch_sniper_cmd(cmd)
                launch_accepted = rc == 0
                if launch_accepted:
                    comms_receipts = self._emit_comms_alerts(
                        pr_number=pr_number,
                        head_sha=head_sha,
                        branch=branch,
                        check_name=check_name,
                        family=classification["family"],
                        deterministic_category=classification["deterministic_category"],
                        brief_path=str(brief_md_path),
                        suspect_files=suspect_files,
                    )
                    dispatched[dedupe_key] = {
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "family": classification["family"],
                        "deterministic_category": classification["deterministic_category"],
                        "check_name": check_name,
                        "brief_path": str(brief_md_path),
                        "suspect_files": suspect_files,
                        "dispatched_at": _utc_iso(now),
                        "returncode": rc,
                        "launch_accepted": True,
                    }
                self._record_merkle(
                    {
                        "action": "dispatch_ci_triage_sniper",
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": check_name,
                        "family": classification["family"],
                        "deterministic_category": classification["deterministic_category"],
                        "brief_path": str(brief_md_path),
                        "suspect_files": suspect_files,
                        "used_jev": bool(classification["used_jev"]),
                        "returncode": rc,
                        "launch_accepted": launch_accepted,
                    }
                )

            event = {
                "action": "dispatch_ci_triage_sniper",
                "pr_number": pr_number,
                "head_sha": head_sha,
                "branch": branch,
                "worktree": worktree,
                "check_name": check_name,
                "family": classification["family"],
                "deterministic_category": classification["deterministic_category"],
                "suspect_files": suspect_files,
                "truncated_suspect_files_count": truncated_count,
                "brief_path": str(brief_md_path),
                "brief_json_path": str(brief_json_path),
                "comms_receipts": comms_receipts,
                "used_jev": classification["used_jev"],
                "dry_run": self.dry_run,
                "returncode": rc,
                "launch_accepted": launch_accepted,
                "cmd": cmd,
            }
            self._emit(event)
            actions.append(event)
            processed_prs.append(pr_number)

        # Resolve tracked open incidents when PRs merge/close or become fully green.
        for pr_key, incident in list(open_incidents.items()):
            if pr_key in draft_pr_keys:
                continue
            resolution: str | None = None
            resolved_head_sha = str(incident.get("first_head_sha") or "")
            if pr_key not in open_pr_map:
                resolution = "closed_or_merged"
            else:
                pr_info = open_pr_map[pr_key]
                checks_raw = pr_info["checks"]
                dict_checks = [c for c in checks_raw if isinstance(c, dict)]
                if (
                    dict_checks
                    and len(dict_checks) == len(checks_raw)
                    and all(_check_status_token(c) in _GREEN_CHECK_STATES for c in dict_checks)
                ):
                    resolution = "checks_green"
                    resolved_head_sha = str(pr_info["head_sha"])

            if resolution is not None:
                raw_first_ts = incident.get("first_failed_ts")
                first_failed_ts = (
                    float(raw_first_ts)
                    if not isinstance(raw_first_ts, bool)
                    and isinstance(raw_first_ts, (int, float))
                    and math.isfinite(float(raw_first_ts))
                    else float(now)
                )
                ttg = max(0.0, float(now) - first_failed_ts)
                resolved_entry = {
                    "pr_number": incident.get("pr_number"),
                    "first_head_sha": incident.get("first_head_sha", ""),
                    "resolved_head_sha": resolved_head_sha,
                    "deterministic_category": incident.get("deterministic_category", "test_regression"),
                    "family": incident.get("family", "isolated_test_failure"),
                    "first_failed_ts": first_failed_ts,
                    "resolved_ts": now,
                    "time_to_green_sec": round(ttg, 4),
                    "resolution": resolution,
                }
                mttg_history.append(resolved_entry)
                del open_incidents[pr_key]
                self._emit(
                    {
                        "action": "mttg_resolved",
                        **resolved_entry,
                        "dry_run": self.dry_run,
                    }
                )

        mttg_metrics = compute_mttg_metrics(mttg_history, open_incidents)

        if not self.dry_run:
            state["mttg_metrics"] = mttg_metrics
            state["updated_at"] = _utc_iso(now)
            _write_json_atomic(self.state_path, state)

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "scanned_prs": len(prs),
            "actions": actions,
            "dry_run": self.dry_run,
            "mttg_metrics": mttg_metrics,
            "processed_prs": processed_prs,
            "deferred_prs": deferred_prs,
            "skipped_draft_prs": skipped_draft_prs,
            "budget_exhausted": budget_exhausted,
            "elapsed_ms": elapsed_ms,
        }

    def run_daemon(self, *, max_iterations: int | None = None) -> list[dict[str, Any]]:
        """Run continuous CI triage polling loop until interrupted or ``max_iterations`` reached."""
        results: list[dict[str, Any]] = []
        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            results.append(self.run_once())
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            time.sleep(max(1, int(self.interval)))
        return results
