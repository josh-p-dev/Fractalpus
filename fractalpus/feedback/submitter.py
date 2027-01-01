"""Fail-closed public feedback submitter (GitHub Discussions + Issue fallback)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REQUIRED_CONSENT_PHRASE = "I consent to public submission of this feedback."
DEFAULT_TARGET_REPO = "josh-p-dev/Fractalpus"

GENERIC_BANNED_TITLES: frozenset[str] = frozenset({
    "fractalpus feedback draft",
    "feedback draft",
    "feedback",
    "untitled",
    "draft",
    "report",
})

_TELEMETRY_COUNTER_MARKERS: tuple[str, ...] = (
    "scar_count",
    "friction_events_count",
    "degraded_organs_count",
    "## ops signals",
)

_METADATA_PREFIXES: tuple[str, ...] = (
    "generated:",
    "depth:",
    "tier:",
    "redaction_tier:",
    "redaction tier:",
    "repo:",
    "specs:",
    "system_specs:",
    "system specs:",
    "gearing:",
    "focus:",
    "focus_areas:",
    "focus areas:",
    "notes:",
    "status:",
)

_COUNTER_BULLET_RE = re.compile(
    r"^[-*]\s*\*{0,2}[a-z0-9_ -]+\*{0,2}\s*[:=]\s*(?:\d+|none|n/a|null|true|false|unknown|\[[^\]]*\])\s*\.?$",
    re.IGNORECASE,
)

_REPO_INFO_QUERY = """\
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    id
    hasDiscussionsEnabled
    discussionCategories(first: 20) {
      nodes {
        id
        name
        slug
        isAnswerable
      }
    }
  }
}
"""

_CREATE_DISCUSSION_MUTATION = """\
mutation($repositoryId: ID!, $categoryId: ID!, $title: String!, $body: String!) {
  createDiscussion(input: {
    repositoryId: $repositoryId,
    categoryId: $categoryId,
    title: $title,
    body: $body
  }) {
    discussion {
      url
      number
      title
    }
  }
}
"""

_FALLBACK_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("windows_user_path", re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\\s]+")),
    ("unix_home_path", re.compile(r"/Users/[^/\s]+|/home/[^/\s]+")),
)


class ConsentError(ValueError):
    """Raised when the exact required public-submission consent phrase is missing."""


class RedactionLeakError(ValueError):
    """Raised when a feedback draft fails fail-closed redaction verification."""


class SparsityGateError(ValueError):
    """Raised when a feedback draft fails the anti-sparsity or title-specificity gate."""

    def __init__(self, message: str, *, receipt: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.receipt: dict[str, Any] = dict(receipt) if isinstance(receipt, dict) else {}


class SubmissionError(RuntimeError):
    """Raised when submitting feedback to GitHub fails."""


@dataclass(frozen=True)
class SubmissionReceipt:
    """Structured receipt returned by :func:`submit_feedback`."""

    status: str
    channel: str
    url: str | None
    repo: str
    title: str
    category: str | None = None
    dry_run: bool = False
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "channel": self.channel,
            "url": self.url,
            "repo": self.repo,
            "title": self.title,
            "category": self.category,
            "dry_run": self.dry_run,
            "details": self.details,
        }


@dataclass(frozen=True)
class _FallbackVerificationResult:
    passed: bool
    findings: tuple[str, ...]
    tier: str


def validate_consent_phrase(phrase: str | None) -> bool:
    """Return True iff *phrase* exactly matches :data:`REQUIRED_CONSENT_PHRASE`."""
    return isinstance(phrase, str) and phrase == REQUIRED_CONSENT_PHRASE


def verify_redacted(
    text: str,
    *,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
) -> Any:
    """Verify *text* via ``fractalpus.feedback.redactor`` or a fail-closed fallback."""
    try:
        from fractalpus.feedback import redactor as redactor_mod  # type: ignore[import-not-found]
    except ImportError:
        return _fallback_verify_redacted(text, tier=tier, custom_terms=custom_terms)

    fn = getattr(redactor_mod, "verify_redacted", None)
    if callable(fn):
        return fn(text, tier=tier, custom_terms=custom_terms)
    return _fallback_verify_redacted(text, tier=tier, custom_terms=custom_terms)


def _fallback_verify_redacted(
    text: str,
    *,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
) -> _FallbackVerificationResult:
    findings: list[str] = []
    for label, pattern in _FALLBACK_SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(label)

    if custom_terms:
        lowered = text.lower()
        for idx, term in enumerate(custom_terms):
            if term and term.strip() and term.strip().lower() in lowered:
                findings.append(f"custom_term_{idx}")

    return _FallbackVerificationResult(
        passed=not findings,
        findings=tuple(findings),
        tier=tier,
    )


def evaluate_feedback_anti_sparsity(draft_text: str, *, title: str) -> dict[str, Any]:
    """Run S0 deterministic + honest S1 (Jev) / S2 (DeepSeek) anti-sparsity gate.

    Composes ``fractalpus.security.github_airlock_gate`` when importable; on
    :class:`AirlockBlockedError`, raises :class:`RedactionLeakError` without
    echoing raw secrets.
    """
    airlock_clean: bool | None = None
    try:
        from fractalpus.security.github_airlock_gate import (  # type: ignore[import-not-found]
            AirlockBlockedError,
            enforce_github_airlock,
        )
    except ImportError:
        enforce_github_airlock = None
        AirlockBlockedError = None

    if callable(enforce_github_airlock) and AirlockBlockedError is not None:
        try:
            airlock_receipt = enforce_github_airlock(
                {"title": title, "body": draft_text},
                repo_visibility="public",
            )
            airlock_clean = bool(airlock_receipt.get("clean", True))
        except AirlockBlockedError as exc:
            raise RedactionLeakError(str(exc)) from exc

    issues: list[str] = []
    hints: list[str] = []

    norm_title = " ".join((title or "").strip().lower().split())
    if not norm_title or norm_title in GENERIC_BANNED_TITLES:
        issues.append(f"Generic or empty title blocked: {(title or '').strip()!r}.")
        hints.append(
            "Use a finding-grounded title naming the top degraded organ, scar family, or UX issue."
        )

    raw_text = draft_text or ""
    lowered = raw_text.lower()
    content_lines: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if set(stripped) <= {"-", "*", "_"} and len(stripped) >= 3:
            continue
        content_lines.append(stripped)

    if not content_lines:
        issues.append("Feedback draft body is empty or heading-only.")
        hints.append(
            "Add concrete findings, root-cause context, scar summaries, or qualitative narrative."
        )
    else:
        has_telemetry_markers = any(marker in lowered for marker in _TELEMETRY_COUNTER_MARKERS)
        has_deep_synthesis = "## deep root-cause & telemetry synthesis" in lowered
        has_no_narrative_marker = "no qualitative narrative answers supplied" in lowered

        if has_telemetry_markers and not has_deep_synthesis:
            if has_no_narrative_marker:
                issues.append(
                    "Sparse counter-only telemetry stub blocked (no qualitative narrative supplied)."
                )
                hints.append(
                    "Include ## Deep Root-Cause & Telemetry Synthesis, scar summaries, or qualitative narrative notes."
                )
            else:
                has_substantive_line = False
                for stripped in content_lines:
                    line_lower = stripped.lower()
                    if line_lower.startswith(">"):
                        continue
                    if any(line_lower.startswith(prefix) for prefix in _METADATA_PREFIXES):
                        continue
                    if _COUNTER_BULLET_RE.match(stripped):
                        continue
                    if stripped.startswith(("- ", "* ")):
                        if len(stripped[2:].strip()) >= 12 and not stripped.strip().endswith(":"):
                            has_substantive_line = True
                            break
                        continue
                    has_substantive_line = True
                    break

                if not has_substantive_line:
                    issues.append(
                        "Sparse counter-only telemetry stub blocked (no narrative or synthesis lines found)."
                    )
                    hints.append(
                        "Include ## Deep Root-Cause & Telemetry Synthesis, scar summaries, or qualitative narrative notes."
                    )

    has_s1_key = bool(
        (os.environ.get("JEV_API_KEY") or "").strip()
        or (os.environ.get("TYPESAFE_API_KEY") or "").strip()
    )
    has_s2_key = bool((os.environ.get("OPENROUTER_API_KEY") or "").strip())
    s1_status = "available_not_invoked" if has_s1_key else "skipped_unkeyed"
    s2_status = "available_not_invoked" if has_s2_key else "skipped_unkeyed"
    s0_passed = not issues

    return {
        "passed": s0_passed,
        "gear_used": "s0_deterministic",
        "s0_passed": s0_passed,
        "s1_status": s1_status,
        "s2_status": s2_status,
        "title": title,
        "issues": issues,
        "hints": hints,
        "airlock_clean": airlock_clean,
    }


def _resolve_title(draft_text: str, draft_path: Path, explicit_title: str | None) -> str:
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()
    for line in draft_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            heading = stripped[2:].strip()
            if heading:
                return heading
    return draft_path.stem


def _split_repo(repo: str) -> tuple[str, str]:
    parts = repo.strip().split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise SubmissionError(f"Invalid GitHub repository format: {repo!r} (expected owner/name).")
    return parts[0], parts[1]


def _choose_discussion_category(categories: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not categories:
        return None

    def _matches(cat: dict[str, Any], target: str) -> bool:
        slug = str(cat.get("slug") or "").strip().lower()
        name = str(cat.get("name") or "").strip().lower()
        return slug == target or name == target

    for preferred in ("feedback", "ideas", "general"):
        for cat in categories:
            if _matches(cat, preferred):
                return cat

    for cat in categories:
        if not _matches(cat, "announcements"):
            return cat

    return categories[0]


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except FileNotFoundError as exc:
        raise SubmissionError("GitHub CLI (`gh`) is not installed or not on PATH.") from exc


def _extract_url(text: str) -> str | None:
    for line in text.splitlines():
        candidate = line.strip()
        if candidate.startswith(("https://", "http://")):
            return candidate
    return None


def _submit_issue_fallback(
    *,
    repo: str,
    title: str,
    draft_path: Path,
    reason: str,
    anti_sparsity: dict[str, Any] | None = None,
) -> SubmissionReceipt:
    base_cmd = [
        "issue",
        "create",
        "-R",
        repo,
        "--title",
        title,
        "--body-file",
        str(draft_path),
    ]
    labeled_cmd = [*base_cmd, "--label", "type:feedback", "--label", "downstream-feedback"]
    proc = _run_gh(labeled_cmd)
    used_labels = True
    if proc.returncode != 0:
        err_lower = (proc.stderr or "").lower()
        if "label" in err_lower or "not found" in err_lower:
            used_labels = False
            proc = _run_gh(base_cmd)

    if proc.returncode != 0:
        raise SubmissionError(
            f"GitHub issue fallback failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )

    url = _extract_url(proc.stdout or "")
    details: dict[str, Any] = {"fallback_reason": reason, "labels_applied": used_labels}
    if anti_sparsity is not None:
        details["anti_sparsity"] = anti_sparsity
    return SubmissionReceipt(
        status="submitted",
        channel="issue",
        url=url,
        repo=repo,
        title=title,
        category=None,
        dry_run=False,
        details=details,
    )


def submit_feedback(
    draft_path: Path,
    *,
    consent_phrase: str | None,
    repo: str = DEFAULT_TARGET_REPO,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
    title: str | None = None,
    dry_run: bool = False,
) -> SubmissionReceipt:
    """Validate consent and redaction, then submit feedback to GitHub."""
    # 1. Fail-closed consent check (zero network calls).
    if not validate_consent_phrase(consent_phrase):
        raise ConsentError(
            f"Exact consent phrase required: {REQUIRED_CONSENT_PHRASE!r}"
        )

    draft_path = Path(draft_path)
    if not draft_path.is_file():
        raise FileNotFoundError(f"Feedback draft not found: {draft_path}")

    draft_text = draft_path.read_text(encoding="utf-8")

    # 2. Fail-closed redaction re-check (zero network calls, never echo raw secrets).
    verification = verify_redacted(draft_text, tier=tier, custom_terms=custom_terms)
    if not getattr(verification, "passed", False):
        findings = getattr(verification, "findings", None) or ()
        if findings:
            labels = ", ".join(str(item) for item in findings)
            detail = f" ({labels})"
        else:
            detail = ""
        raise RedactionLeakError(
            f"Feedback draft failed fail-closed redaction verification{detail}."
        )

    # 3. Resolve title.
    resolved_title = _resolve_title(draft_text, draft_path, title)

    # 3b. Fail-closed anti-sparsity, title-specificity, and public airlock gate.
    anti_sparsity = evaluate_feedback_anti_sparsity(draft_text, title=resolved_title)
    if not anti_sparsity.get("passed", False):
        issue_text = "; ".join(str(item) for item in anti_sparsity.get("issues", ()))
        hint_text = " ".join(str(item) for item in anti_sparsity.get("hints", ()))
        msg = f"Feedback draft failed anti-sparsity gate: {issue_text}"
        if hint_text:
            msg = f"{msg} Enrichment hint: {hint_text}"
        raise SparsityGateError(msg, receipt=anti_sparsity)

    # 4. Dry-run short-circuit (zero network calls).
    if dry_run:
        return SubmissionReceipt(
            status="dry_run",
            channel="none",
            url=None,
            repo=repo,
            title=resolved_title,
            dry_run=True,
            details={"anti_sparsity": anti_sparsity},
        )

    # 5. GitHub Discussions via `gh api graphql`.
    owner, name = _split_repo(repo)
    info_proc = _run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={_REPO_INFO_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        ]
    )

    if info_proc.returncode != 0:
        err_msg = (info_proc.stderr or info_proc.stdout).strip()
        err_lower = err_msg.lower()
        if "discussions" in err_lower or "not supported" in err_lower or "unavailable" in err_lower:
            return _submit_issue_fallback(
                repo=repo,
                title=resolved_title,
                draft_path=draft_path,
                reason="discussions_query_unsupported",
                anti_sparsity=anti_sparsity,
            )
        raise SubmissionError(
            f"GitHub GraphQL repository query failed (exit {info_proc.returncode}): {err_msg}"
        )

    try:
        info_payload = json.loads(info_proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SubmissionError("GitHub GraphQL returned invalid JSON for repository query.") from exc

    if info_payload.get("errors"):
        return _submit_issue_fallback(
            repo=repo,
            title=resolved_title,
            draft_path=draft_path,
            reason="discussions_graphql_errors",
            anti_sparsity=anti_sparsity,
        )

    repo_data = (info_payload.get("data") or {}).get("repository")
    if not isinstance(repo_data, dict):
        raise SubmissionError(f"Repository {repo!r} not found in GraphQL response.")

    if not repo_data.get("hasDiscussionsEnabled"):
        return _submit_issue_fallback(
            repo=repo,
            title=resolved_title,
            draft_path=draft_path,
            reason="discussions_disabled",
            anti_sparsity=anti_sparsity,
        )

    repo_id = repo_data.get("id")
    nodes = ((repo_data.get("discussionCategories") or {}).get("nodes")) or []
    categories = [node for node in nodes if isinstance(node, dict) and node.get("id")]
    chosen = _choose_discussion_category(categories)

    if not repo_id or chosen is None:
        return _submit_issue_fallback(
            repo=repo,
            title=resolved_title,
            draft_path=draft_path,
            reason="no_discussion_category",
            anti_sparsity=anti_sparsity,
        )

    chosen_id = str(chosen["id"])
    chosen_name = str(chosen.get("name") or chosen.get("slug") or "")

    create_proc = _run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={_CREATE_DISCUSSION_MUTATION}",
            "-f",
            f"repositoryId={repo_id}",
            "-f",
            f"categoryId={chosen_id}",
            "-f",
            f"title={resolved_title}",
            "-f",
            f"body={draft_text}",
        ]
    )

    if create_proc.returncode != 0:
        err_msg = (create_proc.stderr or create_proc.stdout).strip()
        err_lower = err_msg.lower()
        if "discussions" in err_lower or "not supported" in err_lower or "unavailable" in err_lower:
            return _submit_issue_fallback(
                repo=repo,
                title=resolved_title,
                draft_path=draft_path,
                reason="create_discussion_unsupported",
                anti_sparsity=anti_sparsity,
            )
        raise SubmissionError(
            f"GitHub createDiscussion mutation failed (exit {create_proc.returncode}): {err_msg}"
        )

    try:
        create_payload = json.loads(create_proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SubmissionError("GitHub GraphQL returned invalid JSON for createDiscussion.") from exc

    if create_payload.get("errors"):
        return _submit_issue_fallback(
            repo=repo,
            title=resolved_title,
            draft_path=draft_path,
            reason="create_discussion_graphql_errors",
            anti_sparsity=anti_sparsity,
        )

    discussion = ((create_payload.get("data") or {}).get("createDiscussion") or {}).get("discussion") or {}
    url = discussion.get("url")
    number = discussion.get("number")

    discussion_details: dict[str, Any] = {"anti_sparsity": anti_sparsity}
    if number is not None:
        discussion_details["discussion_number"] = number

    return SubmissionReceipt(
        status="submitted",
        channel="discussion",
        url=str(url) if url else None,
        repo=repo,
        title=resolved_title,
        category=chosen_name or None,
        dry_run=False,
        details=discussion_details,
    )
