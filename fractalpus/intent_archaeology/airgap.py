"""Fail-closed Bucket-A privacy, secret scrubbing, and zero-commit airgap rails.

Ensures:
1. All harvested prompt text is scrubbed of API keys, bearer/basic tokens,
   PEM private keys, AWS/GCP/OpenRouter/GitHub/Jev credentials, password
   assignments, and machine-local home paths BEFORE anything touches disk.
2. Local raw corpus storage (``.ops/intent_archaeology/``) is excluded via
   ``.git/info/exclude`` (never dirtying tracked ``.gitignore``) and verified
   with ``git check-ignore -q`` before any raw write — failing closed if
   verification fails inside a git repository.
3. Public-safe execution plans and issue blueprints pass
   :func:`verify_public_plan_airgap`, rejecting raw prompt n-gram leaks,
   verbatim quoted user rants, secret patterns, or local home paths.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

AIRGAP_REL_DIR = Path(".ops") / "intent_archaeology"
AIRGAP_EXCLUDE_ENTRY = ".ops/intent_archaeology/"
AIRGAP_EXCLUDE_HEADER = "# Fractalpus intent archaeology local airgap (Bucket-A)"
CORPUS_FILENAME = "prompts_corpus.jsonl"

_REDACTED_MARKER_RE = re.compile(
    r"\[REDACTED(?:_[A-Z0-9_]+)?\]|<USER_HOME>",
)

# Extended secret patterns layered on top of openrouter_client.redact_egress_text.
_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.MULTILINE,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
    (
        "openrouter_key",
        re.compile(r"\bsk-or-v1-[A-Za-z0-9_\-]{12,}\b"),
        "[REDACTED_OPENROUTER_KEY]",
    ),
    (
        "generic_sk_key",
        re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        "gcp_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"),
        "[REDACTED_GCP_KEY]",
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})\b"),
        "[REDACTED_GITHUB_TOKEN]",
    ),
    (
        "jev_typesafe_token",
        re.compile(r"\b(?:jev|ts_live|ts_test|typesafe)_[A-Za-z0-9_\-]{10,}\b", re.IGNORECASE),
        "[REDACTED_JEV_TOKEN]",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])[A-Za-z0-9._\-+/=]{8,}"),
        "Bearer [REDACTED]",
    ),
    (
        "basic_auth_header",
        re.compile(r"(?i)\bBasic\s+(?!\[REDACTED\])[A-Za-z0-9+/=]{12,}"),
        "Basic [REDACTED]",
    ),
    (
        "url_embedded_credentials",
        re.compile(r"(?i)\b(https?|postgres(?:ql)?|mysql|redis|amqp|mongodb(?:\+srv)?)://([^/\s:@]+):([^/\s@]+)@"),
        r"\1://[REDACTED_USER]:[REDACTED_PASS]@",
    ),
    (
        "inline_secret_assignment",
        re.compile(
            r"(?i)([\"']?\b[A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET_KEY|CLIENT_SECRET|PRIVATE_KEY|"
            r"AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|PASSWORD|PASSWD|DB_PASS|SECRET|TOKEN)[\"']?\s*[:=]\s*)"
            r"(?!\"?\[REDACTED)(?:\"([^\"\r\n]{6,})\"|'([^'\r\n]{6,})'|([^\s,;\"'#}\]]{6,}))"
        ),
        r"\1[REDACTED_SECRET]",
    ),
)

_LOCAL_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b[A-Z]:[\\/]Users[\\/][^\\/\s\"']+"),
    re.compile(r"(?<![A-Za-z0-9_])/Users/[^/\s\"']+"),
    re.compile(r"(?<![A-Za-z0-9_])/home/[^/\s\"']+"),
    re.compile(r"(?<![A-Za-z0-9_.\-/])~/(?=[^\s\"'`,;)\]}]*)"),
)

_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_QUOTED_SPAN_RE = re.compile(r'(?:"([^"\r\n]{20,})"|\'([^\'\r\n]{20,})\')')
_BLOCKQUOTE_LINE_RE = re.compile(r"(?m)^\s*>\s*(.{20,})$")


class AirgapViolationError(RuntimeError):
    """Raised fail-closed whenever a Bucket-A privacy or airgap invariant is violated."""

    def __init__(self, message: str, *, violations: Sequence[AirgapViolation] = ()) -> None:
        super().__init__(message)
        self.violations = tuple(violations)


@dataclass(frozen=True)
class AirgapLockReceipt:
    """Receipt verifying ``.ops/intent_archaeology/`` is excluded from git tracking."""

    repo_root: str
    storage_dir: str
    is_git_repo: bool
    exclude_file: str | None
    exclude_entry_present: bool
    git_check_ignore_passed: bool
    tracked_corpus_detected: bool
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "storage_dir": self.storage_dir,
            "is_git_repo": self.is_git_repo,
            "exclude_file": self.exclude_file,
            "exclude_entry_present": self.exclude_entry_present,
            "git_check_ignore_passed": self.git_check_ignore_passed,
            "tracked_corpus_detected": self.tracked_corpus_detected,
            "status": self.status,
        }


@dataclass(frozen=True)
class AirgapViolation:
    """Single fail-closed violation detected by :func:`verify_public_plan_airgap`."""

    code: str
    field_path: str
    detail: str
    evidence_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field_path": self.field_path,
            "detail": self.detail,
            "evidence_sha256": self.evidence_sha256,
        }


@dataclass(frozen=True)
class PublicAirgapVerdict:
    """Outcome of scanning a public-safe blueprint against raw prompt & secret leaks."""

    ok: bool
    violations: tuple[AirgapViolation, ...]
    checked_strings: int
    raw_prompt_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violation_count": len(self.violations),
            "violations": [v.to_dict() for v in self.violations],
            "checked_strings": self.checked_strings,
            "raw_prompt_count": self.raw_prompt_count,
        }


def scrub_secrets_and_paths(text: str) -> tuple[str, int]:
    """Scrub secrets, credentials, and machine-local home paths before storage or egress.

    Returns ``(scrubbed_text, redaction_count)``.
    """
    if not isinstance(text, str):
        return "", 0
    if not text:
        return text, 0

    cleaned = text
    redactions = 0

    for _name, pattern, replacement in _EXTRA_SECRET_PATTERNS:
        cleaned, count = pattern.subn(replacement, cleaned)
        redactions += count

    # Apply shared OpenRouter egress redactor to catch any additional .env or path forms.
    after_shared = redact_egress_text(cleaned)
    if after_shared != cleaned:
        before_markers = len(_REDACTED_MARKER_RE.findall(cleaned))
        after_markers = len(_REDACTED_MARKER_RE.findall(after_shared))
        redactions += max(1, after_markers - before_markers)
        cleaned = after_shared

    for home_pat in _LOCAL_HOME_PATH_PATTERNS:
        cleaned, count = home_pat.subn("<USER_HOME>", cleaned)
        redactions += count

    return cleaned, redactions


def scrub_payload_secrets_and_paths(payload: Any) -> tuple[Any, int]:
    """Recursively scrub secrets and local home paths across nested payloads.

    Handles ``str``, ``Mapping`` (both keys and values), ``list``, ``tuple``,
    and ``set`` while preserving container types (``dict``, ``list``, ``tuple``,
    ``set``). Returns ``(scrubbed_payload, total_redactions)``.
    """
    if isinstance(payload, str):
        return scrub_secrets_and_paths(payload)
    if isinstance(payload, Mapping):
        total = 0
        out_dict: dict[Any, Any] = {}
        for k, v in payload.items():
            sk, kr = scrub_payload_secrets_and_paths(k)
            sv, vr = scrub_payload_secrets_and_paths(v)
            total += kr + vr
            out_dict[sk] = sv
        return out_dict, total
    if isinstance(payload, list):
        total = 0
        out_list: list[Any] = []
        for item in payload:
            si, ir = scrub_payload_secrets_and_paths(item)
            total += ir
            out_list.append(si)
        return out_list, total
    if isinstance(payload, tuple):
        total = 0
        out_items: list[Any] = []
        for item in payload:
            si, ir = scrub_payload_secrets_and_paths(item)
            total += ir
            out_items.append(si)
        return tuple(out_items), total
    if isinstance(payload, set):
        total = 0
        out_set: set[Any] = set()
        for item in payload:
            si, ir = scrub_payload_secrets_and_paths(item)
            total += ir
            out_set.add(si)
        return out_set, total
    return payload, 0


def _run_git(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=15,
        **windows_silent_subprocess_kwargs(),
    )


def _has_git_marker(repo_root: Path) -> bool:
    for candidate in (repo_root, *repo_root.parents):
        if (candidate / ".git").exists():
            return True
    return False


def _resolve_git_exclude_file(repo_root: Path) -> tuple[bool, Path | None]:
    """Return ``(is_git_repo, info_exclude_path)`` supporting normal repos & worktrees.

    Fails closed if a ``.git`` marker exists in ``repo_root`` (or ancestors)
    and ``git rev-parse`` fails or returns unexpected output.
    """
    has_marker = _has_git_marker(repo_root)
    try:
        probe = _run_git(repo_root, ["rev-parse", "--is-inside-work-tree"])
    except (OSError, subprocess.SubprocessError) as exc:
        if has_marker:
            raise AirgapViolationError(
                f"Git discovery failed inside repository {repo_root}: {exc}; failing closed."
            ) from exc
        return False, None

    if probe.returncode != 0 or probe.stdout.strip().lower() != "true":
        if has_marker:
            raise AirgapViolationError(
                f"Git marker found for {repo_root} but `git rev-parse --is-inside-work-tree` "
                f"failed (rc={probe.returncode}); refusing to fall back to non_git_workspace."
            )
        return False, None

    path_proc = _run_git(repo_root, ["rev-parse", "--git-path", "info/exclude"])
    if path_proc.returncode == 0 and path_proc.stdout.strip():
        raw = Path(path_proc.stdout.strip())
        resolved = raw if raw.is_absolute() else (repo_root / raw)
        return True, resolved.resolve()

    # Fallback: resolve git common dir directly.
    common_proc = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if common_proc.returncode == 0 and common_proc.stdout.strip():
        raw_common = Path(common_proc.stdout.strip())
        common_dir = raw_common if raw_common.is_absolute() else (repo_root / raw_common)
        return True, (common_dir.resolve() / "info" / "exclude")

    return True, None


def resolve_airgap_dir(repo_root: str | Path) -> Path:
    """Resolve ``<repo_root>/.ops/intent_archaeology`` and verify containment."""
    root = Path(repo_root).resolve()
    if (root / ".ops").is_symlink() or (root / AIRGAP_REL_DIR).is_symlink():
        raise AirgapViolationError(
            f"Airgap storage path must not traverse or be a symlink under {root}"
        )
    target = (root / AIRGAP_REL_DIR).resolve()
    if not target.is_relative_to(root):
        raise AirgapViolationError(
            f"Airgap storage path escapes repo_root: {target} not under {root}"
        )
    return target


def ensure_airgap_exclude(
    repo_root: str | Path,
    *,
    probe_filename: str = CORPUS_FILENAME,
    create_dir: bool = True,
) -> AirgapLockReceipt:
    """Ensure ``.ops/intent_archaeology/`` is excluded in ``.git/info/exclude`` and fail closed.

    Never modifies tracked ``.gitignore``. Inside a git repository, verifies:
    1. No file under ``.ops/intent_archaeology/`` is already tracked in the git index.
    2. ``git check-ignore -q .ops/intent_archaeology/<probe_filename>`` returns 0.

    Raises :class:`AirgapViolationError` if either check fails in a git repository.
    """
    if (
        not isinstance(probe_filename, str)
        or not probe_filename.strip()
        or "/" in probe_filename
        or "\\" in probe_filename
        or ".." in probe_filename
    ):
        raise AirgapViolationError(
            f"Invalid probe_filename {probe_filename!r}: must be a non-empty filename without '/', '\\', or '..'."
        )
    root = Path(repo_root).resolve()
    storage_dir = resolve_airgap_dir(root)
    is_git, exclude_path = _resolve_git_exclude_file(root)

    if not is_git:
        if create_dir:
            storage_dir.mkdir(parents=True, exist_ok=True)
        return AirgapLockReceipt(
            repo_root=root.as_posix(),
            storage_dir=storage_dir.as_posix(),
            is_git_repo=False,
            exclude_file=None,
            exclude_entry_present=False,
            git_check_ignore_passed=False,
            tracked_corpus_detected=False,
            status="non_git_workspace",
        )

    if exclude_path is None:
        raise AirgapViolationError(
            f"Unable to resolve .git/info/exclude for git repository {root}; failing closed."
        )

    # Reject if ANY file under .ops/intent_archaeology/ is tracked in git index
    tracked_dir_proc = _run_git(
        root,
        ["ls-files", "--", AIRGAP_EXCLUDE_ENTRY.rstrip("/")],
    )
    if tracked_dir_proc.returncode != 0:
        raise AirgapViolationError(
            f"Unable to verify git index cleanliness for {AIRGAP_EXCLUDE_ENTRY} "
            f"(rc={tracked_dir_proc.returncode}); failing closed."
        )
    if tracked_dir_proc.stdout.strip():
        tracked_files = [ln.strip() for ln in tracked_dir_proc.stdout.splitlines() if ln.strip()]
        raise AirgapViolationError(
            f"Refusing to write airgapped artifacts: tracked file(s) exist under "
            f"{AIRGAP_EXCLUDE_ENTRY} ({', '.join(tracked_files[:3])}) — tracked by git."
        )

    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing_text = ""
    if exclude_path.is_file():
        existing_text = exclude_path.read_text(encoding="utf-8", errors="replace")

    normalized_lines = {line.strip() for line in existing_text.splitlines()}
    entry_present = (
        AIRGAP_EXCLUDE_ENTRY in normalized_lines
        or AIRGAP_EXCLUDE_ENTRY.rstrip("/") in normalized_lines
    )
    if not entry_present:
        prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
        addition = f"{prefix}{AIRGAP_EXCLUDE_HEADER}\n{AIRGAP_EXCLUDE_ENTRY}\n"
        with exclude_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(addition)
        entry_present = True

    for probe_name in sorted({probe_filename, CORPUS_FILENAME, "audit_report.json"}):
        rel_probe = f"{AIRGAP_EXCLUDE_ENTRY}{probe_name}"
        check_proc = _run_git(root, ["check-ignore", "-q", rel_probe])
        if check_proc.returncode != 0:
            raise AirgapViolationError(
                f"Fail-closed airgap lock failed: `git check-ignore -q {rel_probe}` "
                f"exited {check_proc.returncode} in {root}. Refusing to write airgapped artifacts."
            )

    if create_dir:
        storage_dir.mkdir(parents=True, exist_ok=True)

    return AirgapLockReceipt(
        repo_root=root.as_posix(),
        storage_dir=storage_dir.as_posix(),
        is_git_repo=True,
        exclude_file=exclude_path.as_posix(),
        exclude_entry_present=entry_present,
        git_check_ignore_passed=True,
        tracked_corpus_detected=False,
        status="git_exclude_verified",
    )


def _iter_strings(obj: Any, prefix: str = "$") -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _iter_strings(v, f"{prefix}.{k}")
    elif isinstance(obj, (list, tuple, set)):
        for idx, item in enumerate(obj):
            yield from _iter_strings(item, f"{prefix}[{idx}]")


def _normalize_words(text: str) -> tuple[str, ...]:
    return tuple(_WORD_TOKEN_RE.findall(text.lower()))


def _normalize_collapsed(text: str) -> str:
    return " ".join(text.lower().split())


def _extract_raw_prompt_texts(raw_prompts: Sequence[Any]) -> list[str]:
    texts: list[str] = []
    for item in raw_prompts:
        if isinstance(item, str):
            val = item.strip()
        elif isinstance(item, Mapping):
            val = str(item.get("text") or "").strip()
        else:
            val = str(getattr(item, "text", "") or "").strip()
        if val:
            texts.append(val)
    return texts


def _short_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def verify_public_plan_airgap(
    blueprint: Any,
    raw_prompts: Sequence[Any] = (),
    *,
    min_ngram_words: int = 6,
    min_verbatim_chars: int = 24,
) -> PublicAirgapVerdict:
    """Scan a public-safe execution plan / GitHub issue blueprint for private leaks.

    Rejects:
    - Any unredacted secret pattern (API keys, tokens, PEM blocks, password assignments)
    - Any machine-local user home directory path (Windows, macOS, or Linux)
    - Any raw user prompt n-gram overlap (>= ``min_ngram_words`` contiguous tokens)
    - Any verbatim quoted user prompt span (>= ``min_verbatim_chars`` characters)
    """
    if (
        isinstance(min_ngram_words, bool)
        or not isinstance(min_ngram_words, int)
        or min_ngram_words < 1
    ):
        raise ValueError(
            f"min_ngram_words must be a positive integer, got {min_ngram_words!r}."
        )
    if (
        isinstance(min_verbatim_chars, bool)
        or not isinstance(min_verbatim_chars, int)
        or min_verbatim_chars < 1
    ):
        raise ValueError(
            f"min_verbatim_chars must be a positive integer, got {min_verbatim_chars!r}."
        )

    prompt_texts = _extract_raw_prompt_texts(raw_prompts)
    ngram_size = max(3, min_ngram_words)

    raw_ngrams: set[tuple[str, ...]] = set()
    raw_collapsed_list: list[str] = []
    for text in prompt_texts:
        words = _normalize_words(text)
        if len(words) >= ngram_size:
            for i in range(len(words) - ngram_size + 1):
                raw_ngrams.add(words[i : i + ngram_size])
        collapsed = _normalize_collapsed(text)
        if len(collapsed) >= min_verbatim_chars:
            raw_collapsed_list.append(collapsed)

    violations: list[AirgapViolation] = []
    checked_strings = 0

    for field_path, text in _iter_strings(blueprint):
        if not text:
            continue
        checked_strings += 1

        # 1. Secret patterns
        for pat_name, pat, _repl in _EXTRA_SECRET_PATTERNS:
            match = pat.search(text)
            if match is not None:
                violations.append(
                    AirgapViolation(
                        code="SECRET_LEAK",
                        field_path=field_path,
                        detail=f"Detected secret pattern '{pat_name}' in public blueprint field.",
                        evidence_sha256=_short_sha256(match.group(0)),
                    )
                )

        # Also check shared openrouter egress redactor for .env / other secrets not covered above.
        if redact_egress_text(text) != text:
            already_flagged = any(
                v.field_path == field_path and v.code in ("SECRET_LEAK", "LOCAL_HOME_PATH_LEAK")
                for v in violations
            )
            if not already_flagged:
                # Distinguish home path vs secret
                home_hit = any(hp.search(text) for hp in _LOCAL_HOME_PATH_PATTERNS)
                if not home_hit:
                    violations.append(
                        AirgapViolation(
                            code="SECRET_LEAK",
                            field_path=field_path,
                            detail="Detected credential or .env secret pattern via egress redactor.",
                            evidence_sha256=_short_sha256(text),
                        )
                    )

        # 2. Local home paths
        for home_pat in _LOCAL_HOME_PATH_PATTERNS:
            hmatch = home_pat.search(text)
            if hmatch is not None:
                violations.append(
                    AirgapViolation(
                        code="LOCAL_HOME_PATH_LEAK",
                        field_path=field_path,
                        detail="Detected machine-local user home path in public blueprint field.",
                        evidence_sha256=_short_sha256(hmatch.group(0)),
                    )
                )
                break

        # 3. Raw prompt n-gram overlap
        if raw_ngrams:
            words = _normalize_words(text)
            if len(words) >= ngram_size:
                for i in range(len(words) - ngram_size + 1):
                    gram = words[i : i + ngram_size]
                    if gram in raw_ngrams:
                        violations.append(
                            AirgapViolation(
                                code="RAW_PROMPT_NGRAM_LEAK",
                                field_path=field_path,
                                detail=(
                                    f"Public blueprint field contains a {ngram_size}-word phrase "
                                    "copied verbatim from private user prompt history."
                                ),
                                evidence_sha256=_short_sha256(" ".join(gram)),
                            )
                        )
                        break

        # 4. Verbatim quoted user rants / blockquotes
        if raw_collapsed_list:
            quoted_candidates: list[str] = []
            for qm in _QUOTED_SPAN_RE.finditer(text):
                span = (qm.group(1) or qm.group(2) or "").strip()
                if span:
                    quoted_candidates.append(span)
            for bm in _BLOCKQUOTE_LINE_RE.finditer(text):
                span = bm.group(1).strip()
                if span:
                    quoted_candidates.append(span)

            for cand in quoted_candidates:
                norm_cand = _normalize_collapsed(cand)
                if len(norm_cand) < min_verbatim_chars:
                    continue
                if any(norm_cand in raw_c for raw_c in raw_collapsed_list):
                    violations.append(
                        AirgapViolation(
                            code="VERBATIM_QUOTE_LEAK",
                            field_path=field_path,
                            detail="Public blueprint contains verbatim quoted user prompt text.",
                            evidence_sha256=_short_sha256(norm_cand),
                        )
                    )
                    break

    return PublicAirgapVerdict(
        ok=len(violations) == 0,
        violations=tuple(violations),
        checked_strings=checked_strings,
        raw_prompt_count=len(prompt_texts),
    )


def assert_public_plan_airgap(
    blueprint: Any,
    raw_prompts: Sequence[Any] = (),
    *,
    min_ngram_words: int = 6,
    min_verbatim_chars: int = 24,
) -> PublicAirgapVerdict:
    """Fail-closed wrapper around :func:`verify_public_plan_airgap`."""
    verdict = verify_public_plan_airgap(
        blueprint,
        raw_prompts,
        min_ngram_words=min_ngram_words,
        min_verbatim_chars=min_verbatim_chars,
    )
    if not verdict.ok:
        summary = "; ".join(f"{v.code}@{v.field_path}" for v in verdict.violations[:5])
        raise AirgapViolationError(
            f"Public plan airgap gate FAILED ({len(verdict.violations)} violation(s)): {summary}",
            violations=verdict.violations,
        )
    return verdict


__all__ = [
    "AIRGAP_EXCLUDE_ENTRY",
    "AIRGAP_REL_DIR",
    "CORPUS_FILENAME",
    "AirgapLockReceipt",
    "AirgapViolation",
    "AirgapViolationError",
    "PublicAirgapVerdict",
    "assert_public_plan_airgap",
    "ensure_airgap_exclude",
    "resolve_airgap_dir",
    "scrub_payload_secrets_and_paths",
    "scrub_secrets_and_paths",
    "verify_public_plan_airgap",
]
