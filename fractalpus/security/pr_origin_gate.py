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

import argparse
import ast
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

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

REASON_MISSING_TRUSTED_BASE = "missing_trusted_base"
REASON_IMMUTABLE_RAIL_MODIFIED = "immutable_rail_modified"
REASON_IMMUTABLE_RAIL_APPROVED = "immutable_rail_approved_by_maintainer_label"
REASON_NO_IMMUTABLE_RAILS_TOUCHED = "no_immutable_rails_touched"
DEFAULT_TRUSTED_RAIL_MANIFEST_PATH = "fractalpus/rsi/immutable_rails_cells/constants.py"
MAINTAINER_APPROVAL_LABELS: tuple[str, ...] = ("policy-change-reviewed",)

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
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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
        "written_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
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
            now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc
        ).astimezone(timezone.utc)
    else:
        effective_now = datetime.now(timezone.utc)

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


@dataclass(frozen=True)
class TrustedBaseRailDecision:
    """Immutable decision returned by :func:`evaluate_trusted_base_immutable_rails`."""

    ok: bool
    exit_code: int
    reason: str
    base_sha: str
    head_sha: str
    manifest_source: str
    changed_files: tuple[str, ...]
    touched_rails: tuple[str, ...]
    pr_labels: tuple[str, ...]
    approval_label_matched: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "manifest_source": self.manifest_source,
            "changed_files": list(self.changed_files),
            "touched_rails": list(self.touched_rails),
            "pr_labels": list(self.pr_labels),
            "approval_label_matched": self.approval_label_matched,
            "details": dict(self.details),
        }


def _normalize_rel_path(raw: str) -> str:
    text = raw.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _parse_pr_labels(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return tuple(part.strip() for part in text.split(",") if part.strip())
            if isinstance(parsed, list):
                return tuple(str(item).strip() for item in parsed if str(item).strip())
            return ()
        return tuple(part.strip() for part in text.split(",") if part.strip())
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    return ()


def _git_run(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _resolve_commit(repo_root: Path, ref: str) -> str | None:
    cleaned = str(ref or "").strip()
    if not cleaned:
        return None
    proc = _git_run(repo_root, ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"])
    if proc.returncode != 0:
        return None
    resolved = proc.stdout.strip()
    return resolved or None


def _extract_ast_string_collection(tree: ast.Module, name: str) -> tuple[str, ...]:
    for node in tree.body:
        target_name = ""
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    target_name = target.id
                    value_node = node.value
                    break
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            target_name = node.target.id
            value_node = node.value
        if target_name and value_node is not None:
            try:
                value = ast.literal_eval(value_node)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                return ()
            if isinstance(value, (tuple, list, set, frozenset)):
                return tuple(
                    _normalize_rel_path(item)
                    for item in value
                    if isinstance(item, str) and item.strip()
                )
    return ()


def load_trusted_rail_manifest_from_base(
    repo_root: Path | str,
    base_sha: str,
    *,
    rail_file: str = DEFAULT_TRUSTED_RAIL_MANIFEST_PATH,
) -> tuple[dict[str, tuple[str, ...]] | None, str, str, dict[str, Any]]:
    """Load the immutable-rail manifest strictly from ``base_sha`` via ``git show``."""
    repo = Path(repo_root)
    norm_rail_file = _normalize_rel_path(rail_file)
    resolved_base = _resolve_commit(repo, base_sha)
    if not resolved_base:
        return (
            None,
            "",
            "",
            {"error": "base_commit_not_found", "base_sha": str(base_sha or "").strip()},
        )

    manifest_source = f"git_show:{resolved_base}:{norm_rail_file}"
    show_proc = _git_run(repo, ["show", f"{resolved_base}:{norm_rail_file}"])
    if show_proc.returncode != 0:
        return (
            None,
            resolved_base,
            manifest_source,
            {
                "error": "manifest_not_found_in_base",
                "stderr": show_proc.stderr.strip(),
            },
        )

    try:
        tree = ast.parse(show_proc.stdout, filename=norm_rail_file)
    except SyntaxError as exc:
        return (
            None,
            resolved_base,
            manifest_source,
            {"error": "manifest_ast_parse_failed", "detail": str(exc)},
        )

    exact_set: set[str] = {
        norm_rail_file,
        "fractalpus.config.json",
        ".ops/fractalpus.json",
    }
    for sym in (
        "IMMUTABLE_EXACT_FILES",
        "_ALL_PR_WATCHED_EXACT_FILES",
        "_PROTECTED_GUARD_FILES",
    ):
        exact_set.update(_extract_ast_string_collection(tree, sym))

    prefix_set: set[str] = {".github/workflows/"}
    prefix_set.update(_extract_ast_string_collection(tree, "IMMUTABLE_PREFIXES"))

    glob_set: set[str] = set(_extract_ast_string_collection(tree, "IMMUTABLE_GLOBS"))

    manifest = {
        "exact_files": tuple(sorted(exact_set)),
        "prefixes": tuple(sorted(prefix_set)),
        "globs": tuple(sorted(glob_set)),
    }
    return (manifest, resolved_base, manifest_source, {})


def _matches_trusted_rail(path: str, manifest: Mapping[str, tuple[str, ...]]) -> bool:
    norm = _normalize_rel_path(path)
    if norm in manifest.get("exact_files", ()):
        return True
    for prefix in manifest.get("prefixes", ()):
        if prefix and norm.startswith(prefix):
            return True
    posix = PurePosixPath(norm)
    for pattern in manifest.get("globs", ()):
        if not pattern:
            continue
        if fnmatch.fnmatchcase(norm, pattern):
            return True
        if pattern.startswith("**/") and fnmatch.fnmatchcase(norm, pattern[3:]):
            return True
        try:
            if posix.match(pattern):
                return True
        except ValueError:
            continue
    return False


def evaluate_trusted_base_immutable_rails(
    repo_root: Path | str,
    base_sha: str,
    head_sha: str = "HEAD",
    *,
    pr_labels: Any = None,
    rail_file: str = DEFAULT_TRUSTED_RAIL_MANIFEST_PATH,
    approval_labels: Sequence[str] = MAINTAINER_APPROVAL_LABELS,
) -> TrustedBaseRailDecision:
    """Verify PR diff against the trusted base commit's immutable-rail manifest."""
    repo = Path(repo_root)
    labels = _parse_pr_labels(pr_labels)
    manifest, resolved_base, manifest_source, load_details = (
        load_trusted_rail_manifest_from_base(repo, base_sha, rail_file=rail_file)
    )
    if manifest is None or not resolved_base:
        return TrustedBaseRailDecision(
            ok=False,
            exit_code=1,
            reason=REASON_MISSING_TRUSTED_BASE,
            base_sha=str(base_sha or "").strip(),
            head_sha=str(head_sha or "").strip(),
            manifest_source=manifest_source,
            changed_files=(),
            touched_rails=(),
            pr_labels=labels,
            details=load_details,
        )

    resolved_head = _resolve_commit(repo, head_sha)
    if not resolved_head:
        return TrustedBaseRailDecision(
            ok=False,
            exit_code=1,
            reason=REASON_MISSING_TRUSTED_BASE,
            base_sha=resolved_base,
            head_sha=str(head_sha or "").strip(),
            manifest_source=manifest_source,
            changed_files=(),
            touched_rails=(),
            pr_labels=labels,
            details={"error": "head_commit_not_found", "head_sha": str(head_sha or "").strip()},
        )

    diff_proc = _git_run(
        repo,
        ["-c", "core.quotepath=false", "diff", "--name-only", f"{resolved_base}...{resolved_head}"],
    )
    if diff_proc.returncode != 0:
        return TrustedBaseRailDecision(
            ok=False,
            exit_code=1,
            reason=REASON_MISSING_TRUSTED_BASE,
            base_sha=resolved_base,
            head_sha=resolved_head,
            manifest_source=manifest_source,
            changed_files=(),
            touched_rails=(),
            pr_labels=labels,
            details={"error": "git_diff_failed", "stderr": diff_proc.stderr.strip()},
        )

    changed_files = tuple(
        sorted(
            {
                _normalize_rel_path(line)
                for line in diff_proc.stdout.splitlines()
                if line.strip()
            }
        )
    )
    touched_rails = tuple(
        path for path in changed_files if _matches_trusted_rail(path, manifest)
    )
    if not touched_rails:
        return TrustedBaseRailDecision(
            ok=True,
            exit_code=0,
            reason=REASON_NO_IMMUTABLE_RAILS_TOUCHED,
            base_sha=resolved_base,
            head_sha=resolved_head,
            manifest_source=manifest_source,
            changed_files=changed_files,
            touched_rails=(),
            pr_labels=labels,
        )

    allowed_label_set = {lbl.strip() for lbl in approval_labels if str(lbl).strip()}
    matched_label = next((lbl for lbl in labels if lbl in allowed_label_set), "")
    if matched_label:
        return TrustedBaseRailDecision(
            ok=True,
            exit_code=0,
            reason=REASON_IMMUTABLE_RAIL_APPROVED,
            base_sha=resolved_base,
            head_sha=resolved_head,
            manifest_source=manifest_source,
            changed_files=changed_files,
            touched_rails=touched_rails,
            pr_labels=labels,
            approval_label_matched=matched_label,
        )

    return TrustedBaseRailDecision(
        ok=False,
        exit_code=1,
        reason=REASON_IMMUTABLE_RAIL_MODIFIED,
        base_sha=resolved_base,
        head_sha=resolved_head,
        manifest_source=manifest_source,
        changed_files=changed_files,
        touched_rails=touched_rails,
        pr_labels=labels,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for trusted-base immutable-rail diff verification."""
    parser = argparse.ArgumentParser(
        description="Zero-Trust PR Origin Gate & Trusted-Base Immutable Rails Verifier"
    )
    parser.add_argument(
        "--check-immutable-rails",
        action="store_true",
        help="Verify changed files against the trusted base commit immutable-rail manifest.",
    )
    parser.add_argument("--repo-root", default=".", help="Path to git repository root.")
    parser.add_argument("--base-sha", default="", help="Trusted base commit SHA or ref.")
    parser.add_argument("--head-sha", default="HEAD", help="PR head commit SHA or ref.")
    parser.add_argument(
        "--pr-labels",
        default="",
        help="PR labels as JSON array string or comma-separated list.",
    )
    parser.add_argument(
        "--rail-file",
        default=DEFAULT_TRUSTED_RAIL_MANIFEST_PATH,
        help="Path to immutable-rail constants manifest inside the trusted base commit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON decision payload to stdout.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.check_immutable_rails:
        parser.error("--check-immutable-rails is required for CLI invocation")

    decision = evaluate_trusted_base_immutable_rails(
        args.repo_root,
        args.base_sha,
        args.head_sha,
        pr_labels=args.pr_labels,
        rail_file=args.rail_file,
    )
    if args.as_json:
        sys.stdout.write(json.dumps(decision.to_dict(), indent=2, sort_keys=True) + "\n")
    else:
        status = "OK" if decision.ok else "BLOCKED"
        sys.stdout.write(f"{status}: {decision.reason}\n")
    return decision.exit_code


def evaluate_pr_origin_pqc_provenance(
    provenance: Any,
    *,
    repo_dir: Path | str | None = None,
    approval_receipt: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> Any:
    """Delegate PR-origin provenance verification to the SHA-384 PQC verifier."""
    from fractalpus.security.pr_origin_pqc_verifier import verify_pr_origin_provenance

    return verify_pr_origin_provenance(
        provenance,
        repo_dir=str(repo_dir) if repo_dir is not None else None,
        approval_receipt=approval_receipt,
        now_utc=now_utc,
    )


__all__ = [
    "BLOCKED_ACTIONS",
    "DEFAULT_BASE_REPO_FULL_NAME",
    "DEFAULT_TRUSTED_RAIL_MANIFEST_PATH",
    "MAINTAINER_APPROVAL_LABELS",
    "REASON_ALLOWED_FOUNDER_APPROVAL",
    "REASON_ALLOWED_SOLE_FOUNDER",
    "REASON_BLOCKED_SHA_MISMATCH",
    "REASON_BLOCKED_UNTRUSTED",
    "REASON_IMMUTABLE_RAIL_APPROVED",
    "REASON_IMMUTABLE_RAIL_MODIFIED",
    "REASON_MISSING_TRUSTED_BASE",
    "REASON_NO_IMMUTABLE_RAILS_TOUCHED",
    "SOLE_FOUNDER_ASSOCIATION",
    "SOLE_FOUNDER_LOGIN",
    "PROriginGateDecision",
    "PROriginGateError",
    "TrustedBaseRailDecision",
    "evaluate_pr_origin_gate",
    "evaluate_pr_origin_pqc_provenance",
    "evaluate_trusted_base_immutable_rails",
    "load_founder_pr_approval_receipt",
    "load_trusted_rail_manifest_from_base",
    "main",
    "require_founder_pr_approval",
    "write_founder_pr_approval_receipt",
]


if __name__ == "__main__":
    raise SystemExit(main())
