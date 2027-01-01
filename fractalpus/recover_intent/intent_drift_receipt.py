"""Fail-closed Intent Drift Receipt Emitter (IntentDriftReceiptV1).

Validates ``.ops/MISSION.json`` (or supplied mission data/path), verifies the
target ``git_ref`` and committed goal paths via ``git``, prevents path
traversal, redacts machine-local host paths and secret tokens, and emits a
tamper-evident SHA-256 sealed ``IntentDriftReceiptV1``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"',;)\]}]+")
_MAC_HOME_RE = re.compile(r"/Users/[^\s\"',;)\]}]+")
_LINUX_HOME_RE = re.compile(r"/home/[^\s\"',;)\]}]+")
_BEARER_RE = re.compile(r"(Bearer)\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}"
    r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[0-9A-Za-z_\-]{20,})\b"
)
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|token|secret|password)\s*([:=])\s*['\"]?([^\s'\",;]{6,})['\"]?",
    re.IGNORECASE,
)

_VALID_GOAL_STATUSES = frozenset({"verified", "missing", "unverified", "superseded"})
_VALID_VERDICTS = frozenset({"ALIGNED", "DRIFT_DETECTED", "FAIL_CLOSED"})


def _redact_text(text: str) -> str:
    """Redact machine-local host paths and common secret patterns."""
    if not text:
        return ""
    redacted = _WIN_PATH_RE.sub("<LOCAL_PATH>", text)
    redacted = _MAC_HOME_RE.sub("<LOCAL_PATH>", redacted)
    redacted = _LINUX_HOME_RE.sub("<LOCAL_PATH>", redacted)
    redacted = _BEARER_RE.sub(r"\1 <REDACTED>", redacted)
    redacted = _SECRET_TOKEN_RE.sub("<REDACTED_SECRET>", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1\2<REDACTED_SECRET>", redacted)
    return redacted


@dataclass(frozen=True)
class GoalEvidenceV1:
    """Per-goal verification evidence embedded inside ``IntentDriftReceiptV1``."""

    goal_id: str
    statement: str
    status: str
    matched_paths: tuple[str, ...] = ()
    missing_paths: tuple[str, ...] = ()
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": _redact_text(self.goal_id),
            "statement": _redact_text(self.statement),
            "status": self.status,
            "matched_paths": [_redact_text(p) for p in self.matched_paths],
            "missing_paths": [_redact_text(p) for p in self.missing_paths],
            "evidence": _redact_text(self.evidence),
        }


@dataclass(frozen=True)
class IntentDriftReceiptV1:
    """Tamper-evident, fail-closed receipt for intent-vs-git drift verification."""

    ok: bool
    verdict: str
    reasons: tuple[str, ...]
    scope_repo: str
    expected_repo: str
    mission_status: str
    superseded_by: str | None
    git_ref: str
    git_commit_sha: str
    git_verified: bool
    drift_score: float
    matched_goals: tuple[str, ...]
    missing_goals: tuple[str, ...]
    unverified_goals: tuple[str, ...]
    goal_evidence: tuple[GoalEvidenceV1, ...]
    emitted_at_utc: str
    receipt_sha256: str
    schema_version: str = "IntentDriftReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "verdict": self.verdict,
            "reasons": [_redact_text(r) for r in self.reasons],
            "scope_repo": _redact_text(self.scope_repo),
            "expected_repo": _redact_text(self.expected_repo),
            "mission_status": _redact_text(self.mission_status),
            "superseded_by": (
                _redact_text(self.superseded_by) if self.superseded_by is not None else None
            ),
            "git_ref": _redact_text(self.git_ref),
            "git_commit_sha": self.git_commit_sha,
            "git_verified": self.git_verified,
            "drift_score": round(float(self.drift_score), 6),
            "matched_goals": [_redact_text(g) for g in self.matched_goals],
            "missing_goals": [_redact_text(g) for g in self.missing_goals],
            "unverified_goals": [_redact_text(g) for g in self.unverified_goals],
            "goal_evidence": [e.to_dict() for e in self.goal_evidence],
            "emitted_at_utc": self.emitted_at_utc,
            "receipt_sha256": self.receipt_sha256,
        }


def compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest excluding ``receipt_sha256``."""
    canonical_payload = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def verify_intent_drift_receipt(receipt: IntentDriftReceiptV1 | Mapping[str, Any]) -> bool:
    """Verify SHA-256 tamper-evidence and fail-closed consistency invariants."""
    if isinstance(receipt, IntentDriftReceiptV1):
        data = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = dict(receipt)
    else:
        return False

    recorded_sha = data.get("receipt_sha256")
    if not isinstance(recorded_sha, str) or not recorded_sha:
        return False

    expected_sha = compute_receipt_sha256(data)
    if recorded_sha != expected_sha:
        return False

    verdict = data.get("verdict")
    if verdict not in _VALID_VERDICTS:
        return False

    ok = data.get("ok")
    git_verified = data.get("git_verified")
    drift_score = data.get("drift_score")
    missing_goals = data.get("missing_goals")
    unverified_goals = data.get("unverified_goals")

    if not isinstance(ok, bool) or not isinstance(git_verified, bool):
        return False
    if not isinstance(drift_score, (int, float)) or isinstance(drift_score, bool):
        return False
    if not isinstance(missing_goals, (list, tuple)) or not isinstance(
        unverified_goals, (list, tuple)
    ):
        return False

    if verdict == "ALIGNED":
        if not ok:
            return False
        if not git_verified:
            return False
        if float(drift_score) != 0.0:
            return False
        if len(missing_goals) > 0 or len(unverified_goals) > 0:
            return False
    elif ok:
        return False

    return True


def _normalize_repo(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _extract_raw_paths(entry: Mapping[str, Any]) -> list[str]:
    result: list[str] = []
    for key in ("paths", "target_paths", "files"):
        vals = entry.get(key)
        if isinstance(vals, (list, tuple)):
            for v in vals:
                s = str(v).strip()
                if s:
                    result.append(s)
    return list(dict.fromkeys(result))


def _resolve_safe_rel_posix(resolved_root: Path, raw_path: str) -> str | None:
    """Resolve ``raw_path`` inside ``resolved_root`` and return POSIX relative path.

    Returns ``None`` if the path escapes ``resolved_root`` or is absolute.
    """
    normalized = raw_path.replace("\\", "/").strip()
    if not normalized:
        return None
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        return None
    try:
        candidate = (resolved_root / normalized).resolve()
        rel = candidate.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    rel_posix = rel.as_posix()
    if not rel_posix or rel_posix == "." or rel_posix.startswith(".."):
        return None
    return rel_posix


def _run_git(resolved_root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(resolved_root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _build_sealed_receipt(
    *,
    ok: bool,
    verdict: str,
    reasons: list[str],
    scope_repo: str,
    expected_repo: str,
    mission_status: str,
    superseded_by: str | None,
    git_ref: str,
    git_commit_sha: str,
    git_verified: bool,
    drift_score: float,
    matched_goals: list[str],
    missing_goals: list[str],
    unverified_goals: list[str],
    goal_evidence: list[GoalEvidenceV1],
    emitted_at_utc: str,
) -> IntentDriftReceiptV1:
    clean_reasons = tuple(_redact_text(r) for r in reasons)
    clean_scope = _redact_text(scope_repo)
    clean_expected = _redact_text(expected_repo)
    clean_status = _redact_text(mission_status)
    clean_superseded = (
        _redact_text(superseded_by) if superseded_by is not None else None
    )
    clean_ref = _redact_text(git_ref)
    clean_matched = tuple(_redact_text(g) for g in matched_goals)
    clean_missing = tuple(_redact_text(g) for g in missing_goals)
    clean_unverified = tuple(_redact_text(g) for g in unverified_goals)
    clean_evidence = tuple(goal_evidence)
    rounded_score = round(float(drift_score), 6)

    unsigned_dict: dict[str, Any] = {
        "schema_version": "IntentDriftReceiptV1",
        "ok": ok,
        "verdict": verdict,
        "reasons": list(clean_reasons),
        "scope_repo": clean_scope,
        "expected_repo": clean_expected,
        "mission_status": clean_status,
        "superseded_by": clean_superseded,
        "git_ref": clean_ref,
        "git_commit_sha": git_commit_sha,
        "git_verified": git_verified,
        "drift_score": rounded_score,
        "matched_goals": list(clean_matched),
        "missing_goals": list(clean_missing),
        "unverified_goals": list(clean_unverified),
        "goal_evidence": [e.to_dict() for e in clean_evidence],
        "emitted_at_utc": emitted_at_utc,
    }
    sha256 = compute_receipt_sha256(unsigned_dict)
    return IntentDriftReceiptV1(
        ok=ok,
        verdict=verdict,
        reasons=clean_reasons,
        scope_repo=clean_scope,
        expected_repo=clean_expected,
        mission_status=clean_status,
        superseded_by=clean_superseded,
        git_ref=clean_ref,
        git_commit_sha=git_commit_sha,
        git_verified=git_verified,
        drift_score=rounded_score,
        matched_goals=clean_matched,
        missing_goals=clean_missing,
        unverified_goals=clean_unverified,
        goal_evidence=clean_evidence,
        emitted_at_utc=emitted_at_utc,
        receipt_sha256=sha256,
    )


def emit_intent_drift_receipt(
    repo_root: str | Path,
    *,
    expected_repo: str | None = None,
    mission_path: str | Path | None = None,
    mission_data: Mapping[str, Any] | None = None,
    git_ref: str = "origin/main",
    verify_git: bool = True,
    now_utc: str | None = None,
) -> IntentDriftReceiptV1:
    """Emit a fail-closed, SHA-256 sealed ``IntentDriftReceiptV1``."""
    resolved_root = Path(repo_root).resolve()
    emitted_at = (
        str(now_utc)
        if now_utc is not None
        else datetime.now(tz=timezone.utc).isoformat()
    )
    expected_repo_str = _normalize_repo(expected_repo) if expected_repo is not None else ""

    reasons: list[str] = []
    scope_repo = ""
    mission_status = ""
    superseded_by: str | None = None
    git_commit_sha = ""
    git_verified = False
    matched_goals: list[str] = []
    missing_goals: list[str] = []
    unverified_goals: list[str] = []
    goal_evidence: list[GoalEvidenceV1] = []

    raw_mission: Any = None
    mission_loaded = False

    if mission_data is not None:
        raw_mission = mission_data
        mission_loaded = True
    else:
        target_mission_path = (
            Path(mission_path) if mission_path is not None else resolved_root / ".ops" / "MISSION.json"
        )
        try:
            text = target_mission_path.read_text(encoding="utf-8-sig")
        except OSError:
            reasons.append("mission_missing")
        else:
            try:
                raw_mission = json.loads(text)
            except ValueError:
                reasons.append("mission_invalid_json")
            else:
                mission_loaded = True

    mission_obj: Mapping[str, Any] | None = None
    if mission_loaded:
        if not isinstance(raw_mission, Mapping):
            reasons.append("mission_not_object")
        else:
            mission_obj = raw_mission
            raw_scope = mission_obj.get("scope_repo")
            scope_repo = str(raw_scope).strip() if isinstance(raw_scope, str) else ""
            raw_status = mission_obj.get("status")
            mission_status = str(raw_status).strip() if raw_status is not None else ""
            if mission_status.lower() != "active":
                reasons.append(f"mission_inactive:{mission_status}")
            raw_superseded = mission_obj.get("superseded_by")
            if _is_non_empty(raw_superseded):
                superseded_by = str(raw_superseded).strip()
                reasons.append("mission_superseded")
            if expected_repo is not None:
                norm_scope = _normalize_repo(scope_repo)
                if not norm_scope:
                    reasons.append("scope_repo_missing")
                elif norm_scope != expected_repo_str:
                    reasons.append("scope_repo_mismatch")

    if verify_git:
        rev_proc = _run_git(resolved_root, ["rev-parse", "--verify", git_ref])
        if rev_proc is not None and rev_proc.returncode == 0 and rev_proc.stdout.strip():
            git_commit_sha = rev_proc.stdout.strip().splitlines()[0].strip()
            git_verified = True
        else:
            git_verified = False
            reasons.append("git_ref_unverified")
    else:
        git_verified = False
        reasons.append("git_verification_skipped")

    goals_list: list[Mapping[str, Any]] = []
    if mission_obj is not None:
        raw_goals = mission_obj.get("goals")
        if isinstance(raw_goals, list):
            for entry in raw_goals:
                if isinstance(entry, Mapping):
                    goals_list.append(entry)
        elif any(
            _is_non_empty(mission_obj.get(k))
            for k in ("mission", "goal", "title", "summary")
        ):
            goals_list.append(
                {
                    "goal_id": str(mission_obj.get("id") or "mission-root"),
                    "statement": str(
                        mission_obj.get("mission")
                        or mission_obj.get("goal")
                        or mission_obj.get("title")
                        or mission_obj.get("summary")
                    ),
                    "paths": mission_obj.get("target_paths") or mission_obj.get("paths") or [],
                    "status": str(mission_obj.get("status") or "active"),
                    "superseded_by": mission_obj.get("superseded_by"),
                }
            )

    for idx, entry in enumerate(goals_list):
        goal_id = _redact_text(str(entry.get("goal_id") or entry.get("id") or f"goal-{idx + 1}"))
        statement = _redact_text(
            str(
                entry.get("statement")
                or entry.get("goal")
                or entry.get("title")
                or entry.get("summary")
                or ""
            )
        )
        entry_status = str(entry.get("status") or "active").strip().lower()
        entry_superseded = entry.get("superseded_by")
        raw_paths = _extract_raw_paths(entry)

        if entry_status == "superseded" or _is_non_empty(entry_superseded):
            missing_goals.append(goal_id)
            goal_evidence.append(
                GoalEvidenceV1(
                    goal_id=goal_id,
                    statement=statement,
                    status="superseded",
                    matched_paths=(),
                    missing_paths=tuple(_redact_text(p) for p in raw_paths),
                    evidence=f"status={entry_status},superseded_by={entry_superseded}",
                )
            )
            continue

        if not raw_paths:
            unverified_goals.append(goal_id)
            goal_evidence.append(
                GoalEvidenceV1(
                    goal_id=goal_id,
                    statement=statement,
                    status="unverified",
                    matched_paths=(),
                    missing_paths=(),
                    evidence="no_declared_paths",
                )
            )
            continue

        matched_paths: list[str] = []
        missing_paths: list[str] = []
        for raw_p in raw_paths:
            rel_posix = _resolve_safe_rel_posix(resolved_root, raw_p)
            if rel_posix is None:
                missing_paths.append(raw_p)
                continue
            if git_verified:
                cat_proc = _run_git(resolved_root, ["cat-file", "-e", f"{git_ref}:{rel_posix}"])
                if cat_proc is not None and cat_proc.returncode == 0:
                    matched_paths.append(rel_posix)
                else:
                    missing_paths.append(rel_posix)
            else:
                missing_paths.append(rel_posix)

        if missing_paths:
            missing_goals.append(goal_id)
            status = "missing"
            evidence = f"{len(missing_paths)}/{len(raw_paths)} paths missing at {git_ref}"
        elif git_verified:
            matched_goals.append(goal_id)
            status = "verified"
            evidence = f"all {len(matched_paths)} paths verified at {git_ref}"
        else:
            unverified_goals.append(goal_id)
            status = "unverified"
            evidence = "git_ref_not_verified"

        goal_evidence.append(
            GoalEvidenceV1(
                goal_id=goal_id,
                statement=statement,
                status=status if status in _VALID_GOAL_STATUSES else "unverified",
                matched_paths=tuple(matched_paths),
                missing_paths=tuple(missing_paths),
                evidence=evidence,
            )
        )

    total_goals = len(goals_list)
    if reasons:
        drift_score = 1.0
        ok = False
        verdict = "FAIL_CLOSED"
    elif total_goals == 0:
        reasons.append("no_mission_goals")
        drift_score = 1.0
        ok = False
        verdict = "FAIL_CLOSED"
    elif missing_goals or unverified_goals:
        drift_score = (len(missing_goals) + len(unverified_goals)) / max(1, total_goals)
        ok = False
        verdict = "DRIFT_DETECTED"
    else:
        drift_score = 0.0
        ok = True
        verdict = "ALIGNED"

    return _build_sealed_receipt(
        ok=ok,
        verdict=verdict,
        reasons=reasons,
        scope_repo=scope_repo,
        expected_repo=expected_repo_str,
        mission_status=mission_status,
        superseded_by=superseded_by,
        git_ref=git_ref,
        git_commit_sha=git_commit_sha,
        git_verified=git_verified,
        drift_score=drift_score,
        matched_goals=matched_goals,
        missing_goals=missing_goals,
        unverified_goals=unverified_goals,
        goal_evidence=goal_evidence,
        emitted_at_utc=emitted_at,
    )


__all__ = [
    "GoalEvidenceV1",
    "IntentDriftReceiptV1",
    "compute_receipt_sha256",
    "emit_intent_drift_receipt",
    "verify_intent_drift_receipt",
]
