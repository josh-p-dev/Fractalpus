"""Zero-Trust PR Origin Gate (S0 deterministic, fail-closed).

Enforces the sole-founder identity rule:
- Only same-repo, non-fork PRs authored by ``josh-p-dev`` with exact
  ``OWNER`` association and a valid commit SHA are trusted without an
  explicit founder approval receipt.
- Any external, collaborator, member, contributor, fork, or metadata-incomplete
  PR is fail-closed blocked from ``auto_merge``, ``fork_code_checkout``,
  ``auto_triage``, and ``agent_dispatch`` until an explicit ``josh-p-dev``
  (``OWNER``) approval receipt bound to the exact ``(pr_number, head_sha)``
  is verified.
- If ``head_sha`` changes after approval (even by 1 character), the PR is
  immediately re-blocked with ``REASON_BLOCKED_SHA_MISMATCH``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SOLE_FOUNDER_LOGIN = "josh-p-dev"
SOLE_FOUNDER_ASSOCIATION = "OWNER"
DEFAULT_BASE_REPO_FULL_NAME = "josh-p-dev/Fractalpus"

BLOCKED_ACTIONS: tuple[str, ...] = (
    "auto_merge",
    "fork_code_checkout",
    "auto_triage",
    "agent_dispatch",
)

REASON_ALLOWED_SOLE_FOUNDER = "sole_founder_same_repo_pr"
REASON_ALLOWED_FOUNDER_APPROVAL = "explicit_founder_approval_verified"
REASON_BLOCKED_UNTRUSTED = "untrusted_external_or_fork_pr_requires_founder_approval"
REASON_BLOCKED_SHA_MISMATCH = "founder_approval_sha_mismatch_reblocked"

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_APPROVAL_REL_DIR = Path(".ops") / "security" / "founder_pr_approvals"


@dataclass(frozen=True)
class PROriginGateDecision:
    """Immutable decision returned by :func:`evaluate_pr_origin_gate`."""

    allowed: bool
    reason: str
    pr_number: int
    head_sha: str
    author_login: str
    author_association: str
    is_cross_repository: bool | None
    head_repo_full_name: str
    base_repo_full_name: str
    blocked_actions: tuple[str, ...] = ()
    approval_verified: bool = False
    approval_source: str = ""
    approval_invalidated_by_sha_change: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "author_login": self.author_login,
            "author_association": self.author_association,
            "is_cross_repository": self.is_cross_repository,
            "head_repo_full_name": self.head_repo_full_name,
            "base_repo_full_name": self.base_repo_full_name,
            "blocked_actions": list(self.blocked_actions),
            "approval_verified": self.approval_verified,
            "approval_source": self.approval_source,
            "approval_invalidated_by_sha_change": self.approval_invalidated_by_sha_change,
            "details": dict(self.details),
        }


class PROriginGateError(PermissionError):
    """Raised when a PR fails :func:`require_founder_pr_approval`."""

    def __init__(self, message: str, *, decision: PROriginGateDecision | None = None) -> None:
        super().__init__(message)
        self.decision = decision


def _safe_int(value: Any) -> int:
    if type(value) is int:
        return value
    if type(value) is str:
        text = value.strip()
        if text.isascii() and text.isdigit():
            try:
                return int(text)
            except ValueError:
                return 0
    return 0


def _is_valid_sha(sha: Any) -> bool:
    return type(sha) is str and bool(sha and _HEX_SHA_RE.fullmatch(sha))


def _has_control_or_null(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _extract_repo_full_name(
    flat_keys: tuple[Any, ...],
    repo_obj: Any,
    owner_obj: Any,
) -> str:
    if isinstance(repo_obj, Mapping):
        name_with_owner = repo_obj.get("nameWithOwner")
        if type(name_with_owner) is str and not _has_control_or_null(name_with_owner):
            cleaned = name_with_owner.strip()
            if cleaned:
                return cleaned
        owner_login = ""
        if isinstance(owner_obj, Mapping):
            raw_owner = owner_obj.get("login")
            if type(raw_owner) is str and not _has_control_or_null(raw_owner):
                cleaned_owner = raw_owner.strip()
                if cleaned_owner:
                    owner_login = cleaned_owner
        repo_name = repo_obj.get("name")
        if type(repo_name) is str and not _has_control_or_null(repo_name):
            cleaned_repo = repo_name.strip()
            if cleaned_repo and owner_login:
                return f"{owner_login}/{cleaned_repo}"
    for candidate in flat_keys:
        if type(candidate) is str and not _has_control_or_null(candidate):
            cleaned_candidate = candidate.strip()
            if cleaned_candidate:
                return cleaned_candidate
    return ""


def _extract_author_login(pr: Mapping[str, Any]) -> str:
    raw = pr.get("author_login")
    if type(raw) is str and raw != "":
        return raw
    author = pr.get("author")
    if isinstance(author, Mapping):
        login = author.get("login")
        if type(login) is str:
            return login
    return ""


def _extract_author_association(pr: Mapping[str, Any]) -> str:
    for key in ("author_association", "authorAssociation"):
        raw = pr.get(key)
        if type(raw) is str and raw != "":
            return raw
    return ""


def _extract_is_cross_repository(pr: Mapping[str, Any]) -> bool | None:
    if "is_cross_repository" in pr:
        val = pr["is_cross_repository"]
        return val if isinstance(val, bool) else None
    if "isCrossRepository" in pr:
        val = pr["isCrossRepository"]
        return val if isinstance(val, bool) else None
    return None


def _extract_head_sha(pr: Mapping[str, Any]) -> str:
    for key in ("head_sha", "headRefOid"):
        raw = pr.get(key)
        if type(raw) is str and raw != "":
            return raw
    return ""


def _parse_utc_iso(value: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _approval_receipt_path(repo_dir: Path | str, pr_number: int) -> Path:
    return Path(repo_dir) / _APPROVAL_REL_DIR / f"pr_{int(pr_number)}.json"


def load_founder_pr_approval_receipt(
    repo_dir: Path | str,
    pr_number: int,
) -> dict[str, Any] | None:
    """Load an on-disk founder PR approval receipt if present and valid JSON dict."""
    num = _safe_int(pr_number)
    if num <= 0:
        return None
    path = _approval_receipt_path(repo_dir, num)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def write_founder_pr_approval_receipt(
    repo_dir: Path | str,
    *,
    pr_number: int,
    head_sha: str,
    approver_login: str = SOLE_FOUNDER_LOGIN,
    approver_association: str = SOLE_FOUNDER_ASSOCIATION,
    approved: bool = True,
    expires_at_utc: str | None = None,
    note: str = "",
) -> Path:
    """Atomically write ``.ops/security/founder_pr_approvals/pr_<N>.json``."""
    num = _safe_int(pr_number)
    if num <= 0:
        raise ValueError("pr_number must be a positive integer")
    sha = str(head_sha).strip()
    if not _is_valid_sha(sha):
        raise ValueError("head_sha must be a valid 7-40 hex commit SHA")

    payload: dict[str, Any] = {
        "pr_number": num,
        "head_sha": sha,
        "approver_login": str(approver_login).strip(),
        "approver_association": str(approver_association).strip(),
        "approved": bool(approved),
        "written_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    if expires_at_utc is not None:
        payload["expires_at_utc"] = str(expires_at_utc).strip()
    if note:
        payload["note"] = str(note)

    target = _approval_receipt_path(repo_dir, num)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".pr_{num}_",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _check_single_receipt(
    receipt: Mapping[str, Any],
    *,
    pr_number: int,
    current_head_sha: str,
    now_utc: datetime,
    source: str,
    is_github_review: bool = False,
) -> tuple[bool, bool, str]:
    """Validate a single receipt or GitHub review.

    Returns ``(verified, sha_mismatch_detected, detail)``.
    """
    if is_github_review:
        author = receipt.get("author")
        raw_login = author.get("login") if isinstance(author, Mapping) else None
        approver_login = raw_login if type(raw_login) is str else ""
        raw_assoc = receipt.get("authorAssociation")
        approver_association = raw_assoc if type(raw_assoc) is str else ""
        raw_state = receipt.get("state")
        is_approved = type(raw_state) is str and raw_state == "APPROVED"
        receipt_pr_num = pr_number
        commit = receipt.get("commit")
        receipt_sha = ""
        if isinstance(commit, Mapping):
            raw_oid = commit.get("oid")
            if type(raw_oid) is str:
                receipt_sha = raw_oid
        if not receipt_sha:
            for key in ("commit_oid", "head_sha"):
                raw_sha = receipt.get(key)
                if type(raw_sha) is str and raw_sha:
                    receipt_sha = raw_sha
                    break
    else:
        raw_login = (
            receipt.get("approver_login")
            if "approver_login" in receipt
            else receipt.get("author_login")
        )
        approver_login = raw_login if type(raw_login) is str else ""
        raw_assoc = None
        for key in ("approver_association", "author_association", "authorAssociation"):
            if key in receipt:
                raw_assoc = receipt.get(key)
                break
        approver_association = raw_assoc if type(raw_assoc) is str else ""
        raw_state = receipt.get("state")
        is_approved = receipt.get("approved") is True or (
            type(raw_state) is str and raw_state == "APPROVED"
        )
        receipt_pr_num = _safe_int(receipt.get("pr_number"))
        receipt_sha = ""
        for key in ("head_sha", "commit_oid"):
            if key in receipt:
                raw_sha = receipt.get(key)
                receipt_sha = raw_sha if type(raw_sha) is str else ""
                break

    if approver_login != SOLE_FOUNDER_LOGIN:
        return (False, False, f"{source}:approver_login_not_founder")
    if approver_association != SOLE_FOUNDER_ASSOCIATION:
        return (False, False, f"{source}:approver_association_not_owner")
    if not is_approved:
        return (False, False, f"{source}:not_approved")
    if pr_number <= 0 or receipt_pr_num != pr_number:
        return (False, False, f"{source}:pr_number_mismatch")

    expires_raw = receipt.get("expires_at_utc")
    if expires_raw is not None:
        if not isinstance(expires_raw, str):
            return (False, False, f"{source}:expires_at_malformed")
        expires_dt = _parse_utc_iso(expires_raw)
        if expires_dt is None:
            return (False, False, f"{source}:expires_at_malformed")
        if now_utc > expires_dt:
            return (False, False, f"{source}:approval_expired")

    if not receipt_sha or not current_head_sha:
        return (False, False, f"{source}:missing_head_sha")

    if receipt_sha.lower() != current_head_sha.lower():
        return (False, True, f"{source}:sha_mismatch")

    return (True, False, source)


def evaluate_pr_origin_gate(
    pr: Mapping[str, Any],
    *,
    repo_dir: Path | str | None = None,
    base_repo_full_name: str | None = None,
    approval_receipt: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> PROriginGateDecision:
    """Evaluate whether a PR is trusted under the sole-founder origin gate."""
    if not isinstance(pr, Mapping):
        return PROriginGateDecision(
            allowed=False,
            reason=REASON_BLOCKED_UNTRUSTED,
            pr_number=0,
            head_sha="",
            author_login="",
            author_association="",
            is_cross_repository=None,
            head_repo_full_name="",
            base_repo_full_name=(base_repo_full_name or DEFAULT_BASE_REPO_FULL_NAME).strip(),
            blocked_actions=BLOCKED_ACTIONS,
            details={"error": "pr_metadata_not_mapping"},
        )

    pr_number = _safe_int(pr.get("pr_number") if "pr_number" in pr else pr.get("number"))
    if pr_number <= 0:
        pr_number = _safe_int(pr.get("number"))

    head_sha = _extract_head_sha(pr)
    author_login = _extract_author_login(pr)
    author_association = _extract_author_association(pr)
    is_cross_repo = _extract_is_cross_repository(pr)

    head_repo = _extract_repo_full_name(
        (
            pr.get("head_repo_full_name"),
            pr.get("head_repo"),
        ),
        pr.get("headRepository"),
        pr.get("headRepositoryOwner"),
    )

    explicit_base = (
        base_repo_full_name.strip()
        if type(base_repo_full_name) is str and not _has_control_or_null(base_repo_full_name)
        else ""
    )
    if explicit_base:
        base_repo = explicit_base
    else:
        base_repo = _extract_repo_full_name(
            (pr.get("base_repo_full_name"),),
            pr.get("baseRepository"),
            pr.get("baseRepositoryOwner"),
        ) or DEFAULT_BASE_REPO_FULL_NAME

    sha_valid = _is_valid_sha(head_sha)
    same_repo_names = bool(
        head_repo and base_repo and head_repo.lower() == base_repo.lower()
    )

    is_sole_founder_trusted = (
        author_login == SOLE_FOUNDER_LOGIN
        and author_association == SOLE_FOUNDER_ASSOCIATION
        and is_cross_repo is False
        and same_repo_names
        and sha_valid
    )

    if is_sole_founder_trusted:
        return PROriginGateDecision(
            allowed=True,
            reason=REASON_ALLOWED_SOLE_FOUNDER,
            pr_number=pr_number,
            head_sha=head_sha,
            author_login=author_login,
            author_association=author_association,
            is_cross_repository=is_cross_repo,
            head_repo_full_name=head_repo,
            base_repo_full_name=base_repo,
            blocked_actions=(),
            approval_verified=False,
            approval_source="",
            approval_invalidated_by_sha_change=False,
        )

    if now_utc is not None:
        effective_now = (
            now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc
        ).astimezone(UTC)
    else:
        effective_now = datetime.now(UTC)

    candidates: list[tuple[Mapping[str, Any], str, bool]] = []
    if isinstance(approval_receipt, Mapping):
        candidates.append((approval_receipt, "inline_receipt", False))
    if repo_dir is not None and pr_number > 0:
        disk_receipt = load_founder_pr_approval_receipt(repo_dir, pr_number)
        if isinstance(disk_receipt, Mapping):
            candidates.append((disk_receipt, "disk_receipt", False))
    reviews = pr.get("reviews")
    if isinstance(reviews, list):
        for review in reviews:
            if isinstance(review, Mapping):
                candidates.append((review, "github_review", True))

    sha_mismatch_seen = False
    mismatch_sources: list[str] = []

    if sha_valid:
        for candidate, source, is_review in candidates:
            verified, sha_mismatch, detail = _check_single_receipt(
                candidate,
                pr_number=pr_number,
                current_head_sha=head_sha,
                now_utc=effective_now,
                source=source,
                is_github_review=is_review,
            )
            if verified:
                return PROriginGateDecision(
                    allowed=True,
                    reason=REASON_ALLOWED_FOUNDER_APPROVAL,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    author_login=author_login,
                    author_association=author_association,
                    is_cross_repository=is_cross_repo,
                    head_repo_full_name=head_repo,
                    base_repo_full_name=base_repo,
                    blocked_actions=(),
                    approval_verified=True,
                    approval_source=source,
                    approval_invalidated_by_sha_change=False,
                )
            if sha_mismatch:
                sha_mismatch_seen = True
                mismatch_sources.append(detail)

    if sha_mismatch_seen:
        return PROriginGateDecision(
            allowed=False,
            reason=REASON_BLOCKED_SHA_MISMATCH,
            pr_number=pr_number,
            head_sha=head_sha,
            author_login=author_login,
            author_association=author_association,
            is_cross_repository=is_cross_repo,
            head_repo_full_name=head_repo,
            base_repo_full_name=base_repo,
            blocked_actions=BLOCKED_ACTIONS,
            approval_verified=False,
            approval_source="",
            approval_invalidated_by_sha_change=True,
            details={"mismatch_sources": mismatch_sources},
        )

    return PROriginGateDecision(
        allowed=False,
        reason=REASON_BLOCKED_UNTRUSTED,
        pr_number=pr_number,
        head_sha=head_sha,
        author_login=author_login,
        author_association=author_association,
        is_cross_repository=is_cross_repo,
        head_repo_full_name=head_repo,
        base_repo_full_name=base_repo,
        blocked_actions=BLOCKED_ACTIONS,
        approval_verified=False,
        approval_source="",
        approval_invalidated_by_sha_change=False,
    )


def require_founder_pr_approval(
    pr: Mapping[str, Any],
    *,
    repo_dir: Path | str | None = None,
    base_repo_full_name: str | None = None,
    approval_receipt: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> PROriginGateDecision:
    """Return decision if allowed, otherwise raise :class:`PROriginGateError`."""
    decision = evaluate_pr_origin_gate(
        pr,
        repo_dir=repo_dir,
        base_repo_full_name=base_repo_full_name,
        approval_receipt=approval_receipt,
        now_utc=now_utc,
    )
    if not decision.allowed:
        raise PROriginGateError(decision.reason, decision=decision)
    return decision


__all__ = [
    "BLOCKED_ACTIONS",
    "DEFAULT_BASE_REPO_FULL_NAME",
    "REASON_ALLOWED_FOUNDER_APPROVAL",
    "REASON_ALLOWED_SOLE_FOUNDER",
    "REASON_BLOCKED_SHA_MISMATCH",
    "REASON_BLOCKED_UNTRUSTED",
    "SOLE_FOUNDER_ASSOCIATION",
    "SOLE_FOUNDER_LOGIN",
    "PROriginGateDecision",
    "PROriginGateError",
    "evaluate_pr_origin_gate",
    "load_founder_pr_approval_receipt",
    "require_founder_pr_approval",
    "write_founder_pr_approval_receipt",
]
