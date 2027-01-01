"""Composable ``gh-portal`` — 3-Gear Yin-Yang GitHub Issues & Mega-Epics Organ.

Gear 0 (Blood / Stdlib S0, $0, fail-closed):
    - ``scrub_issue_payload``: strips secrets and machine-local user-home paths.
    - ``compute_dedup_candidates``: fast token-Jaccard + normalized exact-title filter.
    - ``validate_mega_epic_plan``: strict schema, duplicate-title, disjoint-file, and label-allowlist gate.
    - ``gh_create_issue`` / ``gh_link_sub_issue`` / ``gh_list_open_issues``: argv-only ``gh`` CLI wrappers.

Gear 1 (Jev 1.16.0 S1, fail-open):
    - ``screen_duplicates_jev``: single-request ``Noul`` fan-out across top-N candidates.
    - ``score_atomicity_and_priority_jev``: cyclically-permuted ``Choice`` priority + ``Noul`` atomicity.

Gear 2A (OpenRouter DeepSeek V4.1-1214 S2, fail-open):
    - ``plan_mega_epic``: turns messy intent into a validated ``MegaEpicPlanV1`` JSON plan.
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping, Sequence

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:  # pragma: no cover - fallback when run outside repo root
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

try:
    from fractalpus.budget.ledger import (
        OPENROUTER_DEEPSEEK_V41_1214_MODEL as DEEPSEEK_OPENROUTER_MODEL,
        OPENROUTER_ENDPOINT as OPENROUTER_API_URL,
    )
except Exception:  # pragma: no cover - fallback when run outside repo root
    DEEPSEEK_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"
    OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - fallback when run outside repo root
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}

from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.jev_cells.delta_restraint import SemanticDeltaRestraint

_GH_PORTAL_JEV_RESTRAINT = SemanticDeltaRestraint()

SAFE_LABEL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "type:mega-epic",
        "type:epic",
        "type:feature",
        "type:bug",
        "type:hygiene",
        "type:spike",
        "type:decision",
        "priority:P0",
        "priority:P1",
        "priority:P2",
        "level:L0",
        "level:L1",
        "level:L2",
        "level:L3",
        "status:ready",
        "status:in-progress",
        "status:in-review",
        "status:blocked",
        "needs:enrichment",
        "gear:S0",
        "gear:S1",
        "gear:S2",
        "area:board",
        "area:cli",
        "area:intel",
        "area:security",
        "area:blood",
    }
)

_PRIORITY_CHOICES: tuple[str, str, str] = ("p0", "p1", "p2")
_PRIORITY_PERMUTATIONS: tuple[tuple[str, str, str], ...] = (
    ("p0", "p1", "p2"),
    ("p1", "p2", "p0"),
    ("p2", "p0", "p1"),
)

_SUBSYSTEM_KEYWORDS: tuple[str, ...] = (
    "auth",
    "billing",
    "cli",
    "database",
    "frontend",
    "api",
    "telemetry",
    "ci",
    "scheduler",
    "board",
    "security",
    "payments",
    "infra",
    "deploy",
    "docs",
    "mobile",
    "search",
    "notifications",
    "storage",
    "cache",
)

_SUBSYSTEM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"\b{re.escape(name)}\b")) for name in _SUBSYSTEM_KEYWORDS
)

_EXPLICIT_FILE_COUNT_RE: re.Pattern[str] = re.compile(
    r"\b(?:edit|edits|editing|modify|modifies|modifying|change|changes|changing|"
    r"touch|touches|touching|update|updates|updating|refactor|refactors|refactoring|"
    r"across|affect|affects|affecting|spanning|scope\s*:)\s+(?P<qual>~|about|around|over|more\s+than|at\s+least|up\s+to)?\s*(?P<count>\d+)(?P<plus>\+)?\s+files?\b",
    re.IGNORECASE,
)
_URL_RE: re.Pattern[str] = re.compile(r"https?://\S+", re.IGNORECASE)
_FILE_PATH_RE: re.Pattern[str] = re.compile(r"[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8}")
_KNOWN_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "py",
        "pyi",
        "js",
        "jsx",
        "ts",
        "tsx",
        "mjs",
        "cjs",
        "rs",
        "go",
        "java",
        "kt",
        "c",
        "h",
        "cpp",
        "hpp",
        "cs",
        "rb",
        "php",
        "swift",
        "sql",
        "sh",
        "ps1",
        "bat",
        "json",
        "yaml",
        "yml",
        "toml",
        "ini",
        "cfg",
        "xml",
        "html",
        "css",
        "scss",
        "md",
        "rst",
        "txt",
        "blood",
    }
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("openai_sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "[REDACTED_SECRET]"),
    ("google_aiza", re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"), "[REDACTED_SECRET]"),
    ("github_ghp", re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"), "[REDACTED_SECRET]"),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "[REDACTED_SECRET]"),
    ("slack_xox", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}\b"), "[REDACTED_SECRET]"),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/]+=*"),
        "Bearer [REDACTED_SECRET]",
    ),
)

_HOME_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "win_user_home_backslash",
        re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`<>|]+"),
        "<USER_HOME>",
    ),
    (
        "win_user_home_slash",
        re.compile(r"[A-Za-z]:/Users/[^/\s\"'`<>|]+"),
        "<USER_HOME>",
    ),
    (
        "macos_user_home",
        re.compile(r"(?<![A-Za-z0-9_])/Users/[^/\s\"'`<>|]+"),
        "<USER_HOME>",
    ),
    (
        "linux_user_home",
        re.compile(r"(?<![A-Za-z0-9_])/home/[^/\s\"'`<>|]+"),
        "<USER_HOME>",
    ),
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "with",
    }
)


@dataclass(frozen=True)
class ScrubResult:
    title: str
    body: str
    redactions: tuple[str, ...]
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DedupCandidate:
    number: int
    title: str
    url: str
    score: float
    exact_title_match: bool

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["title"] = _scrub_text(self.title)[0]
        payload["url"] = _scrub_text(self.url)[0]
        return payload


@dataclass(frozen=True)
class DuplicateScreenResult:
    is_duplicate: bool
    best_match: DedupCandidate | None
    probability: float
    candidates_screened: int
    gear_used: str
    scores: dict[int, float]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.best_match is not None:
            payload["best_match"] = self.best_match.to_dict()
        payload["scores"] = {str(k): v for k, v in self.scores.items()}
        return payload


@dataclass(frozen=True)
class AtomicityPriorityResult:
    priority: str
    priority_probabilities: dict[str, float]
    is_atomic: bool
    atomicity_probability: float
    gear_used: str
    error: str | None = None
    split_recommended: bool = False
    split_recommendation: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SubIssueSpec:
    title: str
    body: str
    labels: tuple[str, ...]
    priority: str
    disjoint_files: tuple[str, ...]
    gear_tag: str = "S0"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MegaEpicPlanV1:
    schema_version: str
    epic_title: str
    epic_body: str
    sub_issues: tuple[SubIssueSpec, ...]
    labels: tuple[str, ...] = ("type:mega-epic", "level:L0", "status:ready")
    gear_used: str = "S0"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Gear 0: Blood / Stdlib S0 ($0, fail-closed)
# ---------------------------------------------------------------------------


def _scrub_text(text: str) -> tuple[str, list[str]]:
    hits: list[str] = []
    out = text
    for name, pattern, replacement in (*_SECRET_PATTERNS, *_HOME_PATH_PATTERNS):
        new_out, count = pattern.subn(replacement, out)
        if count > 0:
            hits.append(name)
            out = new_out
    return out, hits


def scrub_issue_payload(title: str, body: str) -> ScrubResult:
    """Fail-closed scrubber stripping secrets and machine-local home paths."""
    if not isinstance(title, str) or not isinstance(body, str):
        raise TypeError("title and body must be strings")
    clean_title, hits_t = _scrub_text(title)
    clean_body, hits_b = _scrub_text(body)
    redactions = tuple(dict.fromkeys([*hits_t, *hits_b]))
    changed = (clean_title != title) or (clean_body != body)
    return ScrubResult(
        title=clean_title,
        body=clean_body,
        redactions=redactions,
        changed=changed,
    )


def _normalize_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _tokenize(text: str) -> frozenset[str]:
    tokens = re.findall(r"[a-z0-9_]{2,}", text.lower())
    return frozenset(t for t in tokens if t not in _STOPWORDS)


def compute_dedup_candidates(
    title: str,
    body: str,
    existing_issues: Sequence[Mapping[str, Any]],
    *,
    top_n: int = 8,
    min_score: float = 0.05,
) -> list[DedupCandidate]:
    """Fast S0 token-Jaccard + normalized exact-title pre-filter."""
    if top_n <= 0:
        return []
    norm_target = _normalize_title(title)
    target_tokens = _tokenize(f"{title} {body}")
    candidates: list[DedupCandidate] = []

    for issue in existing_issues:
        raw_num = issue.get("number")
        if raw_num is None:
            continue
        try:
            num = int(raw_num)
        except (TypeError, ValueError):
            continue
        ex_title = _scrub_text(str(issue.get("title") or ""))[0]
        ex_body = _scrub_text(str(issue.get("body") or ""))[0]
        ex_url = _scrub_text(str(issue.get("url") or ""))[0]
        exact = bool(norm_target and norm_target == _normalize_title(ex_title))
        ex_tokens = _tokenize(f"{ex_title} {ex_body}")
        if exact:
            score = 1.0
        elif target_tokens and ex_tokens:
            union = target_tokens | ex_tokens
            score = len(target_tokens & ex_tokens) / len(union)
        else:
            score = 0.0
        if exact or score >= min_score:
            candidates.append(
                DedupCandidate(
                    number=num,
                    title=ex_title,
                    url=ex_url,
                    score=round(score, 4),
                    exact_title_match=exact,
                )
            )

    candidates.sort(key=lambda c: (not c.exact_title_match, -c.score, c.number))
    return candidates[:top_n]


def _is_safe_relpath(path_str: str) -> bool:
    if not isinstance(path_str, str) or not path_str.strip():
        return False
    norm = path_str.replace("\\", "/").strip()
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    parts = [p for p in norm.split("/") if p]
    return bool(parts) and ".." not in parts


def _validate_plan_schema(
    data: Mapping[str, Any],
) -> tuple[list[str], set[tuple[int, int, str]], list[Mapping[str, Any]]]:
    """Validate MegaEpicPlanV1 schema, titles, labels, and literal relative paths."""
    errors: list[str] = []
    exact_sibling_overlaps: set[tuple[int, int, str]] = set()

    epic_title = data.get("epic_title")
    epic_body = data.get("epic_body")
    if not isinstance(epic_title, str) or not epic_title.strip():
        errors.append("epic_title must be a non-empty string")
    if not isinstance(epic_body, str) or not epic_body.strip():
        errors.append("epic_body must be a non-empty string")

    epic_labels = data.get("labels", ())
    if epic_labels is not None:
        if not isinstance(epic_labels, (list, tuple)):
            errors.append("labels must be a list of strings")
        else:
            for lbl in epic_labels:
                if not isinstance(lbl, str) or lbl not in SAFE_LABEL_ALLOWLIST:
                    errors.append(f"disallowed epic label: {lbl!r}")

    sub_issues = data.get("sub_issues")
    if not isinstance(sub_issues, (list, tuple)) or len(sub_issues) == 0:
        errors.append("sub_issues must be a non-empty list")
        return errors, exact_sibling_overlaps, []

    seen_titles: set[str] = set()
    if isinstance(epic_title, str) and epic_title.strip():
        seen_titles.add(_normalize_title(epic_title))
    claimed_files: dict[str, int] = {}
    normalized_sub_issues: list[Mapping[str, Any]] = []

    for idx, item in enumerate(sub_issues):
        if not isinstance(item, Mapping):
            errors.append(f"sub_issues[{idx}] must be a mapping")
            normalized_sub_issues.append({})
            continue
        normalized_sub_issues.append(item)
        title = item.get("title")
        body = item.get("body")
        labels = item.get("labels")
        priority = item.get("priority")
        disjoint_files = item.get("disjoint_files")

        if not isinstance(title, str) or not title.strip():
            errors.append(f"sub_issues[{idx}].title must be a non-empty string")
        else:
            norm_t = _normalize_title(title)
            if norm_t in seen_titles:
                errors.append(f"duplicate title in plan: {title!r}")
            seen_titles.add(norm_t)

        if not isinstance(body, str) or not body.strip():
            errors.append(f"sub_issues[{idx}].body must be a non-empty string")

        if not isinstance(labels, (list, tuple)):
            errors.append(f"sub_issues[{idx}].labels must be a list")
        else:
            for lbl in labels:
                if not isinstance(lbl, str) or lbl not in SAFE_LABEL_ALLOWLIST:
                    errors.append(f"sub_issues[{idx}] disallowed label: {lbl!r}")

        if not isinstance(priority, str) or priority.lower() not in _PRIORITY_CHOICES:
            errors.append(f"sub_issues[{idx}].priority must be one of p0/p1/p2")

        if not isinstance(disjoint_files, (list, tuple)):
            errors.append(f"sub_issues[{idx}].disjoint_files must be a list")
        else:
            for fpath in disjoint_files:
                if not _is_safe_relpath(str(fpath)):
                    errors.append(f"sub_issues[{idx}] invalid relative path: {fpath!r}")
                    continue
                norm_p = str(fpath).replace("\\", "/").strip()
                if norm_p in claimed_files:
                    prev_idx = claimed_files[norm_p]
                    exact_sibling_overlaps.add((prev_idx, idx, norm_p.lower()))
                    errors.append(
                        f"disjoint_files overlap on {norm_p!r} between sub_issues[{prev_idx}] and sub_issues[{idx}]"
                    )
                else:
                    claimed_files[norm_p] = idx

    return errors, exact_sibling_overlaps, normalized_sub_issues


def _collect_glob_overlap_errors(
    glob_result: Mapping[str, Any],
    *,
    exact_sibling_overlaps: set[tuple[int, int, str]],
) -> list[str]:
    """Format glob-overlap errors while avoiding duplicate exact-path sibling errors."""
    out: list[str] = []
    for ov in glob_result.get("sibling_overlaps") or ():
        if not isinstance(ov, Mapping):
            continue
        a_idx = ov.get("sub_issue_a_index")
        b_idx = ov.get("sub_issue_b_index")
        ga = str(ov.get("glob_a") or "")
        gb = str(ov.get("glob_b") or "")
        if ga.lower() == gb.lower() and (
            (a_idx, b_idx, ga.lower()) in exact_sibling_overlaps
            or (b_idx, a_idx, ga.lower()) in exact_sibling_overlaps
        ):
            continue
        out.append(
            f"disjoint_files glob overlap between sub_issues[{a_idx}] ({ga!r}) and sub_issues[{b_idx}] ({gb!r})"
        )
    for ov in glob_result.get("open_epic_overlaps") or ():
        if not isinstance(ov, Mapping):
            continue
        sub_idx = ov.get("sub_issue_index")
        ga = str(ov.get("glob_a") or "")
        epic_num = ov.get("open_epic_number")
        epic_title = str(ov.get("open_epic_title") or "")
        gb = str(ov.get("glob_b") or "")
        out.append(
            f"disjoint_files overlap with open epic #{epic_num} ({epic_title!r}): "
            f"sub_issues[{sub_idx}] ({ga!r}) <-> {gb!r}"
        )
    return out


def _collect_drift_errors(drift_report: Mapping[str, Any], *, ref: str) -> list[str]:
    """Format Epic-to-code drift findings and ref errors into validation error strings."""
    out: list[str] = []
    ref_error = drift_report.get("ref_error")
    if ref_error:
        out.append(
            f"epic-to-code drift check failed for ref {drift_report.get('ref', ref)!r}: {ref_error}"
        )
    for finding in drift_report.get("findings") or ():
        if not isinstance(finding, Mapping):
            continue
        kind = str(finding.get("kind") or "code_drift")
        sub_idx = finding.get("sub_issue_index")
        path = finding.get("path")
        reason = str(finding.get("reason") or "").strip()
        out.append(f"code drift ({kind}) in sub_issues[{sub_idx}] on {path!r}: {reason}")
    return out


def _load_board_gate_helpers() -> tuple[Any, Any]:
    """Lazily import board_cells gate helpers to avoid circular import at module load."""
    from fractalpus.board_cells.drift_analysis import analyze_epic_code_drift
    from fractalpus.board_cells.glob_overlap import verify_plan_glob_disjointness

    return verify_plan_glob_disjointness, analyze_epic_code_drift


try:
    from fractalpus.security.github_airlock_gate import (
        AirlockBlockedError,
        check_github_egress_airlock,
    )
except ImportError:  # pragma: no cover - fallback when BT-1 is not yet merged
    class AirlockBlockedError(ValueError):  # type: ignore[no-redef]
        """Raised when outbound GitHub content fails the Bucket-A airlock."""

    def check_github_egress_airlock(text: str, *, context: str = "") -> dict[str, Any]:
        clean, hits = _scrub_text(text)
        if hits:
            raise AirlockBlockedError(
                f"airlock blocked ({context or 'github_egress'}): {', '.join(hits)}"
            )
        return {"ok": True, "redactions": [], "clean_text": clean}


try:
    from fractalpus.board_cells.spec_quality_guard import evaluate_spec_quality_s0
except ImportError:  # pragma: no cover - fallback when BT-1 is not yet merged
    evaluate_spec_quality_s0 = None  # type: ignore[assignment]

REQUIRED_PLAN_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("User Story", ("user story",)),
    ("Problem Evidence", ("problem evidence",)),
    (
        "Architectural Invariants & Rejected Alternatives",
        ("architectural invariants", "rejected alternatives"),
    ),
    (
        "Behavioral Acceptance Criteria",
        ("behavioral acceptance criteria", "acceptance criteria"),
    ),
    ("Verification Contract", ("verification contract",)),
)

_HOLLOW_PROXY_AC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:[-*+]\s*(?:\[[ xX]\]\s*)?)?tests?\s+pass(?:es|ed|ing)?\.?\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:[-*+]\s*(?:\[[ xX]\]\s*)?)?code\s+is\s+clean\.?\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:[-*+]\s*(?:\[[ xX]\]\s*)?)?pytest\s+pass(?:es|ed|ing)?\.?\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:[-*+]\s*(?:\[[ xX]\]\s*)?)?works?\s+as\s+expected\.?\s*$", re.IGNORECASE),
)

SIBLING_BOILERPLATE_JACCARD_THRESHOLD: float = 0.65


def _validate_rich_spec_sections(label: str, body: str) -> list[str]:
    """Validate structured living-plan sections and reject hollow proxy AC lines."""
    errors: list[str] = []
    lowered = body.lower()
    for section_name, markers in REQUIRED_PLAN_SECTIONS:
        if not any(marker in lowered for marker in markers):
            errors.append(f"{label} missing required section: {section_name}")
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for pat in _HOLLOW_PROXY_AC_PATTERNS:
            if pat.match(line):
                errors.append(f"{label} contains hollow proxy acceptance criterion: {line!r}")
                break
    return errors


def _check_sibling_boilerplate(sub_issues: Sequence[Mapping[str, Any]]) -> list[str]:
    """Reject duplicate or near-identical sibling sub-issue bodies (SLOP-3)."""
    errors: list[str] = []
    token_sets: list[frozenset[str]] = [
        _tokenize(str(item.get("body") or "")) if isinstance(item, Mapping) else frozenset()
        for item in sub_issues
    ]
    for i in range(len(token_sets)):
        tokens_i = token_sets[i]
        if not tokens_i:
            continue
        for j in range(i + 1, len(token_sets)):
            tokens_j = token_sets[j]
            if not tokens_j:
                continue
            union = tokens_i | tokens_j
            if not union:
                continue
            jaccard = len(tokens_i & tokens_j) / len(union)
            if jaccard > SIBLING_BOILERPLATE_JACCARD_THRESHOLD:
                errors.append(
                    f"SLOP-3 sibling boilerplate detected between sub_issues[{i}] and "
                    f"sub_issues[{j}] (jaccard={jaccard:.3f} > {SIBLING_BOILERPLATE_JACCARD_THRESHOLD:.2f})"
                )
    return errors


def validate_mega_epic_plan(
    plan: Mapping[str, Any] | MegaEpicPlanV1,
    *,
    open_epics: Sequence[Mapping[str, Any]] = (),
    repo_root: str | pathlib.Path | None = None,
    ref: str = "origin/main",
    existing_files: Sequence[str] | frozenset[str] | None = None,
    enforce_drift: bool = False,
    git_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Fail-closed S0 validator for ``MegaEpicPlanV1``. Returns list of errors."""
    data = plan.to_dict() if isinstance(plan, MegaEpicPlanV1) else dict(plan)
    errors, exact_sibling_overlaps, normalized_sub_issues = _validate_plan_schema(data)
    if not normalized_sub_issues:
        return errors

    epic_body = data.get("epic_body")
    if isinstance(epic_body, str) and epic_body.strip():
        errors.extend(_validate_rich_spec_sections("epic_body", epic_body))
    for idx, item in enumerate(normalized_sub_issues):
        sub_body = item.get("body") if isinstance(item, Mapping) else None
        if isinstance(sub_body, str) and sub_body.strip():
            errors.extend(_validate_rich_spec_sections(f"sub_issues[{idx}].body", sub_body))
    errors.extend(_check_sibling_boilerplate(normalized_sub_issues))

    verify_plan_glob_disjointness, analyze_epic_code_drift = _load_board_gate_helpers()
    glob_result = verify_plan_glob_disjointness(normalized_sub_issues, open_epics=open_epics)
    errors.extend(
        _collect_glob_overlap_errors(
            glob_result,
            exact_sibling_overlaps=exact_sibling_overlaps,
        )
    )

    if enforce_drift or existing_files is not None or repo_root is not None:
        drift_report = analyze_epic_code_drift(
            normalized_sub_issues,
            repo_root=repo_root,
            ref=ref,
            existing_files=existing_files,
            runner=git_runner,
        )
        errors.extend(_collect_drift_errors(drift_report, ref=ref))

    return errors


def enforce_plan_precreation_gates(
    plan: Mapping[str, Any] | MegaEpicPlanV1,
    *,
    open_epics: Sequence[Mapping[str, Any]] = (),
    repo_root: str | pathlib.Path | None = None,
    ref: str = "origin/main",
    existing_files: Sequence[str] | frozenset[str] | None = None,
    enforce_drift: bool = True,
    git_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Run schema validation, glob-overlap verification, and live Epic-to-code drift detection."""
    data = plan.to_dict() if isinstance(plan, MegaEpicPlanV1) else dict(plan)
    schema_errors, exact_sibling_overlaps, normalized_sub_issues = _validate_plan_schema(data)

    verify_plan_glob_disjointness, analyze_epic_code_drift = _load_board_gate_helpers()
    if normalized_sub_issues:
        glob_overlap = verify_plan_glob_disjointness(normalized_sub_issues, open_epics=open_epics)
    else:
        glob_overlap = {
            "ok": True,
            "disjoint": True,
            "sibling_overlaps": [],
            "open_epic_overlaps": [],
            "overlaps": [],
            "errors": [],
        }

    drift_report: dict[str, Any] | None = None
    if enforce_drift and normalized_sub_issues:
        drift_report = analyze_epic_code_drift(
            normalized_sub_issues,
            repo_root=repo_root,
            ref=ref,
            existing_files=existing_files,
            runner=git_runner,
        )

    errors: list[str] = list(schema_errors)
    errors.extend(
        _collect_glob_overlap_errors(
            glob_overlap,
            exact_sibling_overlaps=exact_sibling_overlaps,
        )
    )
    if drift_report is not None:
        errors.extend(_collect_drift_errors(drift_report, ref=ref))

    ok = (
        len(errors) == 0
        and bool(glob_overlap.get("ok", True))
        and (drift_report is None or bool(drift_report.get("ok", True)))
    )
    return {
        "ok": ok,
        "schema_errors": schema_errors,
        "glob_overlap": glob_overlap,
        "drift_report": drift_report,
        "errors": errors,
    }


def _default_subprocess_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        check=False,
        shell=False,
        **windows_silent_subprocess_kwargs(),
    )


def gh_list_open_issues(
    repo: str | None = None,
    *,
    limit: int = 100,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch open issues via ``gh issue list`` (argv list, zero shell=True)."""
    clean_repo = repo.strip() if isinstance(repo, str) else ""
    if not clean_repo:
        return []
    argv = [
        "gh",
        "issue",
        "list",
        "--state",
        "open",
        "--limit",
        str(max(1, int(limit))),
        "--json",
        "number,title,body,url,labels",
        "--repo",
        clean_repo,
    ]
    exec_fn = runner or _default_subprocess_runner
    proc = exec_fn(argv)
    if proc.returncode != 0:
        return []
    try:
        parsed = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def gh_create_issue(
    title: str,
    body: str,
    *,
    labels: Sequence[str] = (),
    repo: str | None = None,
    dry_run: bool = False,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Create a GitHub issue via ``gh`` argv list after fail-closed scrubbing."""
    scrubbed = scrub_issue_payload(title, body)
    if not scrubbed.title.strip():
        raise ValueError("Issue title cannot be empty after scrubbing")

    clean_labels: list[str] = []
    for lbl in labels:
        if lbl not in SAFE_LABEL_ALLOWLIST:
            raise ValueError(f"Disallowed label: {lbl!r}")
        clean_labels.append(lbl)

    argv: list[str] = [
        "gh",
        "issue",
        "create",
        "--title",
        scrubbed.title,
        "--body",
        scrubbed.body,
    ]
    clean_repo = repo.strip() if isinstance(repo, str) else ""
    if clean_repo:
        argv.extend(["--repo", clean_repo])
    for lbl in clean_labels:
        argv.extend(["--label", lbl])

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "argv": argv,
            "title": scrubbed.title,
            "body": scrubbed.body,
            "labels": clean_labels,
            "redactions": list(scrubbed.redactions),
        }

    if not clean_repo:
        return {
            "ok": False,
            "dry_run": False,
            "returncode": 2,
            "url": "",
            "number": None,
            "stderr": "target GitHub repository is required for non-dry-run issue creation (pass repo='owner/name')",
            "error": "repo_resolution_failed",
            "redactions": list(scrubbed.redactions),
        }

    exec_fn = runner or _default_subprocess_runner
    proc = exec_fn(argv)
    url = (proc.stdout or "").strip()
    number: int | None = None
    match = re.search(r"/issues/(\d+)\b", url)
    if match:
        number = int(match.group(1))
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "returncode": proc.returncode,
        "url": url,
        "number": number,
        "stderr": (proc.stderr or "").strip(),
        "redactions": list(scrubbed.redactions),
    }


def gh_link_sub_issue(
    epic_number: int,
    child_number: int,
    *,
    repo: str | None = None,
    dry_run: bool = False,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Link a child issue to a parent epic via native GitHub GraphQL ``addSubIssue``."""
    if epic_number <= 0 or child_number <= 0:
        raise ValueError("epic_number and child_number must be positive integers")

    from fractalpus.board_cells import subissues as _subissues

    preview_mut = _subissues.build_add_subissue_mutation("<parent_node_id>", "<child_node_id>")
    preview_argv: list[str] = [
        "gh",
        "api",
        "graphql",
        "-H",
        "GraphQL-Features: sub_issues",
        "-f",
        f"query={preview_mut['query']}",
    ]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "method": "native_addSubIssue",
            "epic_number": epic_number,
            "child_number": child_number,
            "argv": preview_argv,
        }

    if runner is not None:
        clean_repo = repo.strip() if isinstance(repo, str) else ""
        if not clean_repo:
            return {
                "ok": False,
                "dry_run": False,
                "method": "native_addSubIssue",
                "epic_number": epic_number,
                "child_number": child_number,
                "returncode": 2,
                "stdout": "",
                "stderr": "target GitHub repository is required for non-dry-run sub-issue link (pass repo='owner/name')",
                "error": "repo_resolution_failed",
            }
        # Resolve parent & child GraphQL node IDs and invoke addSubIssue through runner.
        view_parent = ["gh", "issue", "view", str(epic_number), "--json", "id", "--repo", clean_repo]
        view_child = ["gh", "issue", "view", str(child_number), "--json", "id", "--repo", clean_repo]
        p_parent = runner(view_parent)
        if p_parent.returncode != 0:
            return {
                "ok": False,
                "dry_run": False,
                "method": "native_addSubIssue",
                "epic_number": epic_number,
                "child_number": child_number,
                "returncode": p_parent.returncode,
                "stdout": (p_parent.stdout or "").strip(),
                "stderr": (p_parent.stderr or "").strip(),
            }
        p_child = runner(view_child)
        if p_child.returncode != 0:
            return {
                "ok": False,
                "dry_run": False,
                "method": "native_addSubIssue",
                "epic_number": epic_number,
                "child_number": child_number,
                "returncode": p_child.returncode,
                "stdout": (p_child.stdout or "").strip(),
                "stderr": (p_child.stderr or "").strip(),
            }
        try:
            parent_id = str(json.loads(p_parent.stdout or "{}").get("id") or "")
            child_id = str(json.loads(p_child.stdout or "{}").get("id") or "")
        except json.JSONDecodeError:
            parent_id, child_id = "", ""
        mut = _subissues.build_add_subissue_mutation(parent_id, child_id)
        gql_argv = [
            "gh",
            "api",
            "graphql",
            "-H",
            "GraphQL-Features: sub_issues",
            "-f",
            f"query={mut['query']}",
            "-f",
            f"parentId={parent_id}",
            "-f",
            f"childId={child_id}",
        ]
        proc = runner(gql_argv)
        return {
            "ok": proc.returncode == 0,
            "dry_run": False,
            "method": "native_addSubIssue",
            "epic_number": epic_number,
            "child_number": child_number,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
        }

    try:
        resolved_repo = _subissues.resolve_repo(repo or "")
        parent_node = _subissues._get_issue_node(resolved_repo, epic_number)
        child_node = _subissues._get_issue_node(resolved_repo, child_number)
        parent_node_id = str(parent_node["id"])
        child_node_id = str(child_node["id"])
        res = _subissues.link_subissue(
            parent_node_id,
            child_node_id,
            epic_number=epic_number,
            child_number=child_number,
        )
        linked = bool(res.get("linked", False) or res.get("ok", False) or res.get("status") in {"linked", "already_linked"})
        if res.get("already_linked") or res.get("status") == "already_linked":
            parent_num = res.get("parent_number")
            raw_parent_id = res.get("parent_id")
            parent_id = (
                raw_parent_id.strip()
                if isinstance(raw_parent_id, str) and raw_parent_id.strip()
                else None
            )
            if parent_id is None and parent_num is None:
                if hasattr(_subissues, "_fetch_child_parent_info"):
                    try:
                        parent_num, parent_id = _subissues._fetch_child_parent_info(
                            parent_node_id,
                            child_node_id,
                        )
                    except Exception:
                        parent_num, parent_id = None, None
                elif hasattr(_subissues, "_fetch_child_parent_number"):
                    try:
                        parent_num = _subissues._fetch_child_parent_number(
                            parent_node_id,
                            child_node_id,
                        )
                    except Exception:
                        parent_num = None
            normalized_parent_id = parent_node_id.strip()
            if parent_id is not None and parent_id != normalized_parent_id:
                return {
                    "ok": False,
                    "dry_run": False,
                    "method": "native_addSubIssue",
                    "epic_number": epic_number,
                    "child_number": child_number,
                    "error": (
                        f"Issue #{child_number} already belongs to parent node {parent_id} "
                        f"(requested parent node {normalized_parent_id}, #{epic_number})"
                    ),
                    "result": res,
                }
            if parent_num is not None and parent_num != epic_number:
                linked = False
            elif parent_id is None and parent_num is None:
                linked = False
        return {
            "ok": linked,
            "dry_run": False,
            "method": "native_addSubIssue",
            "epic_number": epic_number,
            "child_number": child_number,
            "result": res,
        }
    except Exception as exc:
        return {
            "ok": False,
            "dry_run": False,
            "method": "native_addSubIssue",
            "epic_number": epic_number,
            "child_number": child_number,
            "error": str(exc),
        }


# ---------------------------------------------------------------------------
# Gear 1: Jev 1.16.0 S1 (fail-open)
# ---------------------------------------------------------------------------


def _default_jev_ask_pack(
    state: dict[str, Any],
    questions: list[dict[str, Any]],
    *,
    caller_scope: str,
) -> Any:
    from fractalpus import jev_adapter

    return jev_adapter.ask_pack(
        state,
        questions,
        model=MODEL_SLUG_JEV_1_16_0,
        caller_scope=caller_scope,
    )


def _coerce_answers_mapping(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
        out: dict[str, Any] = {}
        for item in obj:
            if isinstance(item, Mapping):
                key = item.get("id") or item.get("question_id") or item.get("key") or item.get("name")
                if key:
                    out[str(key)] = item
        return out
    return {}


def _extract_jev_answers(raw_response: Any) -> dict[str, Any]:
    if isinstance(raw_response, Mapping):
        if "answers" in raw_response:
            coerced = _coerce_answers_mapping(raw_response["answers"])
            if coerced:
                return coerced
        return dict(raw_response)
    if isinstance(raw_response, Sequence) and not isinstance(raw_response, (str, bytes, bytearray)):
        return _coerce_answers_mapping(raw_response)
    answer = getattr(raw_response, "answer", None)
    if isinstance(answer, Mapping):
        if "answers" in answer:
            coerced = _coerce_answers_mapping(answer["answers"])
            if coerced:
                return coerced
        return dict(answer)
    if isinstance(answer, Sequence) and not isinstance(answer, (str, bytes, bytearray)):
        coerced = _coerce_answers_mapping(answer)
        if coerced:
            return coerced
    answers = getattr(raw_response, "answers", None)
    coerced = _coerce_answers_mapping(answers)
    if coerced:
        return coerced
    return {}


def _extract_noul_prob(entry: Any) -> float:
    if isinstance(entry, (int, float)):
        return max(0.0, min(1.0, float(entry)))
    if isinstance(entry, Mapping):
        for key in ("noul", "probability", "prob", "yes_probability", "score", "p", "value"):
            if key in entry and isinstance(entry[key], (int, float)):
                return max(0.0, min(1.0, float(entry[key])))
    return 0.0


def _extract_choice_probs(entry: Any, options: Sequence[str]) -> dict[str, float]:
    out = {opt: 0.0 for opt in options}
    if isinstance(entry, Mapping):
        probs = entry.get("probabilities") or entry.get("probs") or entry
        if isinstance(probs, Mapping):
            lowered = {str(k).lower(): v for k, v in probs.items()}
            for opt in options:
                val = lowered.get(opt.lower())
                if isinstance(val, (int, float)):
                    out[opt] = max(0.0, min(1.0, float(val)))
            if sum(out.values()) > 0:
                return out
        elif isinstance(probs, Sequence) and not isinstance(probs, (str, bytes, bytearray)):
            if len(probs) == len(options):
                for opt, val in zip(options, probs):
                    if isinstance(val, (int, float)):
                        out[opt] = max(0.0, min(1.0, float(val)))
                if sum(out.values()) > 0:
                    return out
        choice = entry.get("choice") or entry.get("answer") or entry.get("value")
        if isinstance(choice, str) and choice.lower() in out:
            out[choice.lower()] = 1.0
            return out
    elif isinstance(entry, Sequence) and not isinstance(entry, (str, bytes, bytearray)):
        if len(entry) == len(options):
            for opt, val in zip(options, entry):
                if isinstance(val, (int, float)):
                    out[opt] = max(0.0, min(1.0, float(val)))
            if sum(out.values()) > 0:
                return out
    elif isinstance(entry, str) and entry.lower() in out:
        out[entry.lower()] = 1.0
        return out
    return out


def screen_duplicates_jev(
    candidate_title: str,
    candidate_body: str,
    top_open_issues: Sequence[Mapping[str, Any] | DedupCandidate],
    *,
    threshold: float = 0.75,
    jev_fn: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None = None,
) -> DuplicateScreenResult:
    """Single-request Jev 1.16 ``Noul`` fan-out for duplicate issue screening (fail-open)."""
    candidates: list[DedupCandidate] = []
    for item in top_open_issues:
        if isinstance(item, DedupCandidate):
            clean_title = _scrub_text(item.title)[0]
            clean_url = _scrub_text(item.url)[0]
            if clean_title != item.title or clean_url != item.url:
                candidates.append(
                    DedupCandidate(
                        number=item.number,
                        title=clean_title,
                        url=clean_url,
                        score=item.score,
                        exact_title_match=item.exact_title_match,
                    )
                )
            else:
                candidates.append(item)
        else:
            candidates.append(
                DedupCandidate(
                    number=int(item["number"]),
                    title=_scrub_text(str(item.get("title") or ""))[0],
                    url=_scrub_text(str(item.get("url") or ""))[0],
                    score=float(item.get("score", 0.0)),
                    exact_title_match=bool(item.get("exact_title_match", False)),
                )
            )

    if not candidates:
        return DuplicateScreenResult(
            is_duplicate=False,
            best_match=None,
            probability=0.0,
            candidates_screened=0,
            gear_used="S0",
            scores={},
        )

    scrubbed = scrub_issue_payload(candidate_title, candidate_body)
    state: dict[str, Any] = {
        "task": "gh_portal_duplicate_screen",
        "candidate": {"title": scrubbed.title, "body": scrubbed.body[:1200]},
        "existing_issues": [
            {"number": c.number, "title": c.title, "s0_jaccard": c.score}
            for c in candidates
        ],
    }
    questions: list[dict[str, Any]] = [
        {
            "id": f"dup_{c.number}",
            "type": "noul",
            "instructions": (
                f"Is the candidate issue '{scrubbed.title}' a duplicate of existing issue "
                f"#{c.number} ('{c.title}')?"
            ),
        }
        for c in candidates
    ]

    try:
        if jev_fn is not None:
            raw = jev_fn(state, questions)
        else:
            def _invoke_dedup_jev() -> Any:
                resp = _default_jev_ask_pack(
                    state, questions, caller_scope="fractalpus.gh_portal.dedup"
                )
                if getattr(resp, "status", "ok") != "ok":
                    raise RuntimeError(str(getattr(resp, "fallback_reason", "jev_unavailable")))
                return resp

            eval_res = _GH_PORTAL_JEV_RESTRAINT.evaluate(
                "gh_portal.dedup",
                {"state": state, "questions": questions},
                _invoke_dedup_jev,
            )
            raw = eval_res.decision
        answers = _extract_jev_answers(raw)
        scores: dict[int, float] = {}
        for c in candidates:
            scores[c.number] = round(_extract_noul_prob(answers.get(f"dup_{c.number}")), 4)
        best = max(candidates, key=lambda c: scores.get(c.number, 0.0))
        best_prob = scores.get(best.number, 0.0)
        return DuplicateScreenResult(
            is_duplicate=best_prob >= threshold,
            best_match=best,
            probability=best_prob,
            candidates_screened=len(candidates),
            gear_used="S1_jev",
            scores=scores,
        )
    except Exception as exc:
        # Fail-open to S0 token-Jaccard scores
        scores = {c.number: round(c.score, 4) for c in candidates}
        best = max(candidates, key=lambda c: (c.exact_title_match, c.score))
        best_prob = 1.0 if best.exact_title_match else round(best.score, 4)
        return DuplicateScreenResult(
            is_duplicate=best.exact_title_match or best_prob >= threshold,
            best_match=best,
            probability=best_prob,
            candidates_screened=len(candidates),
            gear_used="S0_fallback",
            scores=scores,
            error=f"{type(exc).__name__}: {exc}",
        )


def _detect_bloat_signals(title: str, body: str) -> list[str]:
    """Detect multi-subsystem breadth bloat signals (never hardcoded file-count caps)."""
    raw = f"{title}\n{body}"
    lowered = raw.lower()
    signals: list[str] = [
        name for name, pattern in _SUBSYSTEM_PATTERNS if pattern.search(lowered)
    ]
    return signals


def build_split_recommendation(
    title: str,
    body: str,
    *,
    atomicity_probability: float,
    priority: str,
    detected_subsystems: Sequence[str] = (),
) -> dict[str, Any]:
    """Build structured split guidance for non-atomic or bloated issues."""
    del title, body
    prob_rounded = round(float(atomicity_probability), 4)
    subsystems = list(detected_subsystems)
    if subsystems:
        reason = (
            f"Detected scope bloat signals ({', '.join(subsystems)}); "
            f"atomicity probability is {prob_rounded:.4f}."
        )
    else:
        reason = (
            f"Atomicity probability ({prob_rounded:.4f}) is below 0.5; "
            "issue appears too broad for a single atomic slice."
        )
    return {
        "recommended": True,
        "reason": reason,
        "detected_subsystems": subsystems,
        "suggested_action": (
            "Split into smaller atomic sub-issues (single coherent objective, clear subsystem boundary) "
            "or plan via 'fractalpus gh-portal plan'."
        ),
        "atomicity_probability": prob_rounded,
        "priority": priority,
    }


def _infer_priority_local(title: str, body: str) -> str:
    combined = f"{title}\n{body}".lower()
    if any(k in combined for k in ("p0", "critical", "blocker", "security", "outage", "data loss")):
        return "p0"
    if any(k in combined for k in ("p1", "bug", "regression", "broken", "urgent")):
        return "p1"
    return "p2"


def _score_atomicity_and_priority_local(
    title: str,
    body: str,
    *,
    bloat_signals: Sequence[str],
    gear_used: str,
    error: str | None = None,
) -> AtomicityPriorityResult:
    combined = f"{title}\n{body}".lower()
    prio = _infer_priority_local(title, body)
    has_ac = any(k in combined for k in ("acceptance", "verify", "test", "criteria", "- [ ]"))
    is_bloated = len(bloat_signals) >= 3
    atom_prob = 0.25 if is_bloated else (0.85 if has_ac else 0.7)
    is_atomic = atom_prob >= 0.5
    split_recommended = not is_atomic
    split_recommendation = (
        build_split_recommendation(
            title,
            body,
            atomicity_probability=atom_prob,
            priority=prio,
            detected_subsystems=bloat_signals,
        )
        if split_recommended
        else None
    )
    return AtomicityPriorityResult(
        priority=prio,
        priority_probabilities={p: (1.0 if p == prio else 0.0) for p in _PRIORITY_CHOICES},
        is_atomic=is_atomic,
        atomicity_probability=atom_prob,
        gear_used=gear_used,
        error=error,
        split_recommended=split_recommended,
        split_recommendation=split_recommendation,
    )


def score_atomicity_and_priority_jev(
    title: str,
    body: str,
    *,
    disjoint_files: Sequence[str] | None = None,
    jev_fn: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None = None,
    dry_run: bool = False,
) -> AtomicityPriorityResult:
    """Single-request cyclic-permuted ``Choice`` priority + ``Noul`` atomicity (fail-open)."""
    scrubbed = scrub_issue_payload(title, body)
    bloat_signals = list(_detect_bloat_signals(scrubbed.title, scrubbed.body))
    file_count = len(disjoint_files) if disjoint_files is not None else 0
    if dry_run:
        return _score_atomicity_and_priority_local(
            scrubbed.title,
            scrubbed.body,
            bloat_signals=bloat_signals,
            gear_used="S0_dry_run",
        )
    state: dict[str, Any] = {
        "task": "gh_portal_atomicity_priority",
        "title": scrubbed.title,
        "body": scrubbed.body[:2000],
        "disjoint_file_count": file_count,
    }
    priority_criteria = {
        "p0": "Critical blocker, outage, security issue, or data loss",
        "p1": "Important bug, regression, or high-leverage work",
        "p2": "Normal priority feature, hygiene, or backlog item",
    }
    questions: list[dict[str, Any]] = [
        {
            "id": f"priority_perm_{idx}",
            "type": "choice",
            "criteria": {opt: priority_criteria[opt] for opt in perm},
            "instructions": (
                "Select the appropriate priority (p0=critical/blocker, p1=important, p2=normal/backlog) "
                "for this GitHub issue."
            ),
        }
        for idx, perm in enumerate(_PRIORITY_PERMUTATIONS)
    ]
    questions.append(
        {
            "id": "is_atomic",
            "type": "noul",
            "instructions": (
                "Is this issue atomic (single coherent objective, clear subsystem boundary, "
                "and concrete verifiable acceptance criteria)?"
            ),
        }
    )

    try:
        if jev_fn is not None:
            raw = jev_fn(state, questions)
        else:
            raw = _default_jev_ask_pack(
                state, questions, caller_scope="fractalpus.gh_portal.atomicity"
            )
            if getattr(raw, "status", "ok") != "ok":
                raise RuntimeError(str(getattr(raw, "fallback_reason", "jev_unavailable")))
        answers = _extract_jev_answers(raw)
        agg: dict[str, float] = {p: 0.0 for p in _PRIORITY_CHOICES}
        for idx, perm in enumerate(_PRIORITY_PERMUTATIONS):
            probs = _extract_choice_probs(answers.get(f"priority_perm_{idx}"), perm)
            for opt, val in probs.items():
                agg[opt] += val
        avg_probs = {opt: round(val / len(_PRIORITY_PERMUTATIONS), 4) for opt, val in agg.items()}
        if sum(avg_probs.values()) <= 0.0:
            best_priority = _infer_priority_local(scrubbed.title, scrubbed.body)
            avg_probs = {p: (1.0 if p == best_priority else 0.0) for p in _PRIORITY_CHOICES}
        else:
            best_priority = max(_PRIORITY_CHOICES, key=lambda p: avg_probs[p])
        atom_prob = round(_extract_noul_prob(answers.get("is_atomic")), 4)
        is_atomic = atom_prob >= 0.5
        split_recommended = not is_atomic
        split_recommendation = (
            build_split_recommendation(
                scrubbed.title,
                scrubbed.body,
                atomicity_probability=atom_prob,
                priority=best_priority,
                detected_subsystems=bloat_signals,
            )
            if split_recommended
            else None
        )
        return AtomicityPriorityResult(
            priority=best_priority,
            priority_probabilities=avg_probs,
            is_atomic=is_atomic,
            atomicity_probability=atom_prob,
            gear_used="S1_jev",
            split_recommended=split_recommended,
            split_recommendation=split_recommendation,
        )
    except Exception as exc:
        # Fail-open deterministic S0 heuristic
        return _score_atomicity_and_priority_local(
            scrubbed.title,
            scrubbed.body,
            bloat_signals=bloat_signals,
            gear_used="S0_fallback",
            error=f"{type(exc).__name__}: {exc}",
        )


# ---------------------------------------------------------------------------
# Gear 2A: OpenRouter DeepSeek V4.1-1214 S2 (fail-open)
# ---------------------------------------------------------------------------


def _call_openrouter_deepseek(
    system_prompt: str,
    user_prompt: str,
    *,
    client: OpenRouterClient | None = None,
) -> str:
    """Route all gh-portal S2 calls through unified ``OpenRouterClient``."""
    active_client = client or OpenRouterClient(
        endpoint=OPENROUTER_API_URL,
        default_model=DEEPSEEK_OPENROUTER_MODEL,
        cache_enabled=OPENROUTER_API_URL.startswith("https://openrouter.ai/"),
        daily_budget_usd=None,
        auto_provider_routing=True,
        fail_open=False,
    )
    result = active_client.ask_json(
        user_prompt,
        system=system_prompt,
        model=DEEPSEEK_OPENROUTER_MODEL,
        temperature=0.1,
        use_cache=True,
    )
    if not result.ok:
        raise RuntimeError(result.error or "openrouter_call_failed")
    if result.text:
        return result.text
    return json.dumps(result.parsed_json, ensure_ascii=False)


def _deterministic_fallback_plan(clean_intent: str) -> MegaEpicPlanV1:
    lines = [ln.strip(" -*\t") for ln in clean_intent.splitlines() if ln.strip()]
    headline = (lines[0] if lines else "Composable GitHub Workstream")[:90]
    summary = clean_intent.strip() or headline
    epic_title = f"[MEGA] {headline}"
    epic_body = (
        "<!-- needs:enrichment gear_used=s0_deterministic -->\n"
        "## User Story\n"
        f"As a repository operator, I need a structured plan for: {headline}.\n\n"
        "## Problem Evidence\n"
        f"Deterministic S0 fallback generated because S2 planner was unavailable or failed validation.\n"
        f"Raw intent summary: {summary}\n\n"
        "## Architectural Invariants & Rejected Alternatives\n"
        "- Invariant: Disjoint file ownership and Bucket-A secret/path scrubbing before GitHub mutation.\n"
        "- Rejected: Silently masquerading a fallback stub as a completed S2 plan.\n\n"
        "## Behavioral Acceptance Criteria\n"
        "- [ ] Enrich this draft via S2 planner or human review before autonomous dispatch.\n"
        "- [ ] Sub-issue file globs are verified disjoint against open epics.\n\n"
        "## Verification Contract\n"
        "- Run `fractalpus board plan-epic --dry-run` after enrichment and confirm zero validation errors.\n"
    )
    sub = SubIssueSpec(
        title=f"[S0] Implement {headline[:72]}",
        body=(
            "<!-- needs:enrichment gear_used=s0_deterministic -->\n"
            "## User Story\n"
            f"As a builder, I need an enriched implementation spec for: {headline[:72]}.\n\n"
            "## Problem Evidence\n"
            f"Generated by deterministic S0 fallback; requires enrichment before coding.\n"
            f"Scope summary: {summary}\n\n"
            "## Architectural Invariants & Rejected Alternatives\n"
            "- Invariant: Follow existing module boundaries and keep changes strictly scoped.\n"
            "- Rejected: Executing directly from an unenriched stub issue.\n\n"
            "## Behavioral Acceptance Criteria\n"
            "- [ ] Replace this fallback marker with concrete behavioral assertions before launch.\n"
            "- [ ] Confirm outbound issue text passes Bucket-A airlock scrubbing.\n\n"
            "## Verification Contract\n"
            "- Verify target CLI/API behavior with focused regression tests and zero airlock violations.\n"
        ),
        labels=("type:feature", "priority:P1", "level:L2", "status:ready", "needs:enrichment"),
        priority="p1",
        disjoint_files=(),
        gear_tag="S0",
    )
    return MegaEpicPlanV1(
        schema_version="MegaEpicPlanV1",
        epic_title=epic_title,
        epic_body=epic_body,
        sub_issues=(sub,),
        labels=("type:mega-epic", "level:L0", "status:ready", "needs:enrichment"),
        gear_used="s0_deterministic",
    )


def _coerce_plan_from_dict(data: Mapping[str, Any], *, gear_used: str) -> MegaEpicPlanV1:
    raw_subs = data.get("sub_issues") or []
    subs: list[SubIssueSpec] = []
    for item in raw_subs:
        if not isinstance(item, Mapping):
            continue
        subs.append(
            SubIssueSpec(
                title=str(item.get("title") or "").strip(),
                body=str(item.get("body") or "").strip(),
                labels=tuple(str(x) for x in (item.get("labels") or ())),
                priority=str(item.get("priority") or "p1").lower(),
                disjoint_files=tuple(str(x) for x in (item.get("disjoint_files") or ())),
                gear_tag=str(item.get("gear_tag") or "S0"),
            )
        )
    epic_labels = tuple(
        str(x)
        for x in (data.get("labels") or ("type:mega-epic", "level:L0", "status:ready"))
    )
    return MegaEpicPlanV1(
        schema_version="MegaEpicPlanV1",
        epic_title=str(data.get("epic_title") or "").strip(),
        epic_body=str(data.get("epic_body") or "").strip(),
        sub_issues=tuple(subs),
        labels=epic_labels,
        gear_used=gear_used,
    )


def plan_mega_epic(
    raw_intent: str,
    *,
    existing_issues: Sequence[Mapping[str, Any]] = (),
    open_epics: Sequence[Mapping[str, Any]] | None = None,
    repo_root: str | pathlib.Path | None = None,
    ref: str = "origin/main",
    existing_files: Sequence[str] | frozenset[str] | None = None,
    enforce_drift: bool = False,
    git_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    llm_fn: Callable[[str, str], str] | None = None,
    client: OpenRouterClient | None = None,
) -> MegaEpicPlanV1:
    """Turn messy human/agent intent into a validated ``MegaEpicPlanV1`` (fail-open)."""
    scrubbed = scrub_issue_payload("", raw_intent)
    clean_intent = scrubbed.body.strip()
    if not clean_intent:
        return _deterministic_fallback_plan("Untitled workstream")

    effective_open_epics = open_epics if open_epics is not None else existing_issues

    system_prompt = (
        "You are Fractalpus gh-portal planner. Return ONLY valid JSON matching MegaEpicPlanV1: "
        '{"epic_title": str, "epic_body": str, "labels": [...], "sub_issues": '
        '[{"title": str, "body": str, "labels": [...], "priority": "p0"|"p1"|"p2", '
        '"disjoint_files": [...], "gear_tag": "S0"|"S1"|"S2"}]}. '
        "Every epic_body and every sub_issue body MUST include these structured Markdown sections: "
        "## User Story, ## Problem Evidence, ## Architectural Invariants & Rejected Alternatives, "
        "## Behavioral Acceptance Criteria (NO standalone proxy lines like 'tests pass', "
        "'code is clean', 'pytest passes', or 'works as expected'), and ## Verification Contract. "
        "Sibling sub-issue bodies MUST be distinct (no boilerplate duplication). "
        f"Allowed labels ONLY: {sorted(SAFE_LABEL_ALLOWLIST)}."
    )
    existing_summary = [
        {"number": i.get("number"), "title": _scrub_text(str(i.get("title") or ""))[0]}
        for i in list(existing_issues)[:15]
    ]
    user_prompt = json.dumps(
        {"intent": clean_intent, "existing_open_issues": existing_summary},
        ensure_ascii=False,
    )

    try:
        raw_text = (
            llm_fn(system_prompt, user_prompt)
            if llm_fn is not None
            else _call_openrouter_deepseek(system_prompt, user_prompt, client=client)
        )
        # Strip optional markdown code fences
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.IGNORECASE)
        parsed = json.loads(cleaned)
        if not isinstance(parsed, Mapping):
            raise ValueError("LLM output is not a JSON object")
        plan = _coerce_plan_from_dict(parsed, gear_used="S2_deepseek")
        errors = validate_mega_epic_plan(
            plan,
            open_epics=effective_open_epics,
            repo_root=repo_root,
            ref=ref,
            existing_files=existing_files,
            enforce_drift=enforce_drift,
            git_runner=git_runner,
        )
        if errors:
            raise ValueError(f"Schema validation failed: {'; '.join(errors)}")
        return plan
    except Exception:
        return _deterministic_fallback_plan(clean_intent)
