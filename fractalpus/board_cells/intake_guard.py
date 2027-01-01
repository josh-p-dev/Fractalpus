"""3-Gear Intake Guard for ``fractalpus.board_cells`` (Gear 0 S0 + Gear 1 S1).

Wires fail-closed Gear 0 secret, token, home-directory path/username, and
private-vault leakage blocking plus Gear 1 hosted Jev 1.16.0 semantic
deduplication and atomicity/priority scoring into default board mutations.

Design notes:
- Gear 0 (pure stdlib S0, fail-closed): runs before every ``gh`` mutation in
  ``lifecycle.py`` (``create``, ``comment``, ``transition``, ``close``).
  Violation errors report only rule category names, never the matched secret,
  username, or path.
- Gear 1 (hosted ``jev-1.16.0`` S1, fail-open to local S0): reuses
  ``fractalpus.board.gh_portal`` without modifying it. When unkeyed or
  unavailable, degrades cleanly to local S0 exact-title / token-Jaccard dedup.
- No hardcoded model slugs: model identifiers are imported from
  ``fractalpus.config_loader``.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping, Sequence

from ._common import config_loader

def _resolve_jev_model() -> str:
    """Resolve the configured Jev System-1 model slug via ``config_loader``."""
    try:
        cfg = config_loader.load_config()
        jev_cfg = cfg.get("jev") if isinstance(cfg, Mapping) else None
        if isinstance(jev_cfg, Mapping) and jev_cfg.get("model"):
            return str(jev_cfg["model"]).strip()
    except Exception:
        pass
    defaults = getattr(config_loader, "DEFAULT_CONFIG", None)
    if isinstance(defaults, Mapping):
        jev_def = defaults.get("jev")
        if isinstance(jev_def, Mapping) and jev_def.get("model"):
            return str(jev_def["model"]).strip()
    return ""


MODEL_SLUG_JEV_1_16_0: str = _resolve_jev_model()

# Order matters: more specific token formats precede broader ones.
_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_key_block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "openai_sk",
        re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "google_aiza",
        re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "github_pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "github_ghp",
        re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "github_token",
        re.compile(r"\bgh[ousr]_[A-Za-z0-9]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "slack_xox",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+(?!\[REDACTED_SECRET\])[A-Za-z0-9._\-~+/]+=*"),
        "Bearer [REDACTED_SECRET]",
    ),
)

_HOME_PATH_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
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

_PRIVATE_VAULT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_capture_path",
        re.compile(r"(?i)(?:\.ops[/\\]captures[/\\]|[^\s\"'`<>|]*\.gh-capture\.(?:png|mp4)\b)"),
        "[REDACTED_PRIVATE_CAPTURE]",
    ),
    (
        "private_ssh_material",
        re.compile(r"(?:^|[\s\"'`(/\\])(?:\.ssh[/\\]|id_rsa\b|id_ed25519\b)"),
        " [REDACTED_PRIVATE_PATH]",
    ),
)

_ALL_S0_RULES = (*_SECRET_RULES, *_HOME_PATH_RULES, *_PRIVATE_VAULT_RULES)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
        "in", "is", "it", "of", "on", "or", "that", "the", "to", "with",
    }
)


class IntakeGuardError(ValueError):
    """Raised when Gear 0 fail-closed intake inspection blocks a GitHub mutation."""

    def __init__(
        self,
        message: str,
        *,
        violations: Sequence[str] = (),
        action: str = "",
        gear_used: str = "S0_stdlib",
    ) -> None:
        super().__init__(message)
        self.violations: tuple[str, ...] = tuple(violations)
        self.action = action
        self.gear_used = gear_used


class DuplicateIssueError(IntakeGuardError):
    """Raised when Gear 1 semantic dedup blocks creating a duplicate issue."""

    def __init__(
        self,
        message: str,
        *,
        best_match: Mapping[str, Any] | None = None,
        probability: float = 0.0,
        gear_used: str = "S1_jev",
        scores: Mapping[int, float] | None = None,
    ) -> None:
        super().__init__(
            message,
            violations=("duplicate_issue",),
            action="create",
            gear_used=gear_used,
        )
        self.best_match: dict[str, Any] | None = dict(best_match) if best_match is not None else None
        self.probability = float(probability)
        self.scores: dict[int, float] = dict(scores) if scores is not None else {}


@dataclass(frozen=True)
class IntakeScrubResult:
    """Result of Gear 0 secret/home-path/private-vault scrubbing."""

    title: str
    body: str
    redactions: tuple[str, ...]
    changed: bool
    gear_used: str = "S0_stdlib"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _scrub_text_s0(text: str) -> tuple[str, list[str]]:
    hits: list[str] = []
    out = text
    for rule_name, pattern, replacement in _ALL_S0_RULES:
        new_out, count = pattern.subn(replacement, out)
        if count > 0:
            hits.append(rule_name)
            out = new_out
    return out, hits


def _load_gh_portal() -> Any | None:
    """Best-effort lazy import of ``fractalpus.board.gh_portal`` (never required for S0)."""
    try:
        from fractalpus.board import gh_portal
        return gh_portal
    except Exception:
        return None


def scrub_payload(title: str = "", body: str = "") -> IntakeScrubResult:
    """Scrub secrets, home-directory paths/usernames, and private-vault paths.

    Runs pure-stdlib S0 rules unconditionally and folds in
    ``fractalpus.board.gh_portal.scrub_issue_payload`` when available so
    patterns stay aligned with the shared 3-gear portal organ.
    """
    if not isinstance(title, str) or not isinstance(body, str):
        raise TypeError("title and body must be strings")

    hits: list[str] = []
    clean_title, hits_t = _scrub_text_s0(title)
    clean_body, hits_b = _scrub_text_s0(body)
    hits.extend(hits_t)
    hits.extend(hits_b)

    portal = _load_gh_portal()
    if portal is not None and hasattr(portal, "scrub_issue_payload"):
        portal_res = portal.scrub_issue_payload(clean_title, clean_body)
        clean_title = portal_res.title
        clean_body = portal_res.body
        hits.extend(portal_res.redactions)

    redactions = tuple(dict.fromkeys(hits))
    changed = (clean_title != title) or (clean_body != body)
    return IntakeScrubResult(
        title=clean_title,
        body=clean_body,
        redactions=redactions,
        changed=changed,
        gear_used="S0_stdlib",
    )


def guard_outgoing_payload(
    *,
    title: str = "",
    body: str = "",
    action: str = "comment",
    block_on_violation: bool = True,
    repo_visibility: str = "unknown",
    source: str = "",
) -> IntakeScrubResult:
    """Fail-closed Gear 0 interceptor for outgoing GitHub issue mutations.

    When ``block_on_violation`` is True (the default), any detected secret,
    home-directory path/username, or private-vault path raises
    ``IntakeGuardError`` listing only rule category names (zero leaked values),
    followed by the fail-closed ``github_airlock_gate`` check.
    """
    if not isinstance(action, str) or not action.strip():
        raise ValueError("action must be a non-empty string")
    result = scrub_payload(title, body)
    if block_on_violation and result.redactions:
        cats = ", ".join(result.redactions)
        raise IntakeGuardError(
            f"Gear 0 intake guard blocked {action} before calling gh "
            f"(detected: {cats}). Remove secrets, local home paths, and private vault references.",
            violations=result.redactions,
            action=action,
            gear_used=result.gear_used,
        )
    if block_on_violation:
        from fractalpus.security.github_airlock_gate import enforce_github_airlock

        enforce_github_airlock(
            {"title": title, "body": body},
            repo_visibility=repo_visibility,
            source=source,
        )
    if action == "create" and not result.title.strip():
        raise IntakeGuardError(
            "Issue title cannot be empty after Gear 0 scrubbing.",
            violations=("empty_title",),
            action=action,
            gear_used=result.gear_used,
        )
    return result


def _normalize_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _tokenize(text: str) -> frozenset[str]:
    tokens = re.findall(r"[a-z0-9_]{2,}", text.lower())
    return frozenset(t for t in tokens if t not in _STOPWORDS)


def _parse_positive_int(value: Any) -> int | None:
    """Return a positive ``int`` if ``value`` is a strict positive integer, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.isdigit():
            return None
        parsed = int(stripped)
        return parsed if parsed > 0 else None
    return None


def _fallback_dedup_candidates(
    title: str,
    body: str,
    existing_issues: Sequence[Mapping[str, Any]],
    *,
    top_n: int = 8,
    min_score: float = 0.05,
) -> list[dict[str, Any]]:
    norm_target = _normalize_title(title)
    target_tokens = _tokenize(f"{title} {body}")
    candidates: list[dict[str, Any]] = []
    for issue in existing_issues:
        if not isinstance(issue, Mapping):
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        ex_title = str(issue.get("title") or "")
        ex_body = str(issue.get("body") or "")
        ex_url = str(issue.get("url") or "")
        exact = bool(norm_target and norm_target == _normalize_title(ex_title))
        ex_tokens = _tokenize(f"{ex_title} {ex_body}")
        if exact:
            score = 1.0
        elif target_tokens and ex_tokens:
            score = len(target_tokens & ex_tokens) / len(target_tokens | ex_tokens)
        else:
            score = 0.0
        if exact or score >= min_score:
            candidates.append(
                {
                    "number": num,
                    "title": ex_title,
                    "url": ex_url,
                    "score": round(score, 4),
                    "exact_title_match": exact,
                }
            )
    candidates.sort(key=lambda c: (not c["exact_title_match"], -c["score"], c["number"]))
    return candidates[:top_n]


def fetch_open_issues_for_dedup(
    repo: str,
    *,
    run_gh_fn: Callable[..., str] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Best-effort fetch of open issues via ``run_gh_fn`` for Gear 1 dedup."""
    if not run_gh_fn or not repo:
        return []
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    try:
        raw = run_gh_fn(
            [
                "issue",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--limit",
                str(limit),
                "--json",
                "number,title,body,url,labels",
            ]
        )
        if not raw or not raw.strip():
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [
                dict(item)
                for item in parsed
                if isinstance(item, Mapping)
                and _parse_positive_int(item.get("number")) is not None
            ]
        return []
    except Exception:
        return []


def check_duplicate_before_create(
    title: str,
    body: str,
    *,
    repo: str = "",
    existing_issues: Sequence[Mapping[str, Any]] | None = None,
    run_gh_fn: Callable[..., str] | None = None,
    threshold: float = 0.75,
    top_n: int = 8,
    jev_fn: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """Run Gear 0 pre-filter + Gear 1 hosted Jev 1.16.0 semantic dedup before create.

    Gracefully falls back to local S0 exact-title / token-Jaccard scoring when
    ``jev-1.16.0`` is unkeyed or unavailable. Raises ``DuplicateIssueError`` when
    a duplicate is detected unless ``allow_duplicate=True``.
    """
    if not isinstance(title, str) or not isinstance(body, str):
        raise TypeError("title and body must be strings")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not (0.0 <= float(threshold) <= 1.0)
    ):
        raise ValueError("threshold must be a finite number in [0.0, 1.0]")
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n <= 0:
        raise ValueError("top_n must be a positive integer")

    issues: list[Mapping[str, Any]] = (
        [item for item in existing_issues if isinstance(item, Mapping)]
        if existing_issues is not None
        else fetch_open_issues_for_dedup(repo, run_gh_fn=run_gh_fn)
    )
    if not issues:
        return {
            "is_duplicate": False,
            "best_match": None,
            "probability": 0.0,
            "candidates_screened": 0,
            "gear_used": "S0_no_candidates",
            "model": MODEL_SLUG_JEV_1_16_0 or None,
            "scores": {},
            "bypassed": bool(allow_duplicate),
        }

    portal = _load_gh_portal()
    if portal is not None and hasattr(portal, "compute_dedup_candidates"):
        raw_candidates = portal.compute_dedup_candidates(title, body, issues, top_n=top_n)
    else:
        raw_candidates = _fallback_dedup_candidates(title, body, issues, top_n=top_n)

    if not raw_candidates:
        return {
            "is_duplicate": False,
            "best_match": None,
            "probability": 0.0,
            "candidates_screened": 0,
            "gear_used": "S0_no_candidates",
            "model": MODEL_SLUG_JEV_1_16_0 or None,
            "scores": {},
            "bypassed": bool(allow_duplicate),
        }

    if portal is not None and hasattr(portal, "screen_duplicates_jev"):
        screen_res = portal.screen_duplicates_jev(
            title,
            body,
            raw_candidates,
            threshold=threshold,
            jev_fn=jev_fn,
        )
        result_dict = screen_res.to_dict()
        result_dict["model"] = MODEL_SLUG_JEV_1_16_0 or None
        result_dict["bypassed"] = bool(allow_duplicate)
        best_match = result_dict.get("best_match")
        is_dup = bool(result_dict.get("is_duplicate"))
        prob = float(result_dict.get("probability", 0.0))
        gear_used = str(result_dict.get("gear_used") or "S1_jev")
        scores = dict(screen_res.scores)
    else:
        # Pure-stdlib S0 fallback if gh_portal cannot be imported.
        best = raw_candidates[0]
        exact = bool(best.get("exact_title_match"))
        prob = 1.0 if exact else float(best.get("score", 0.0))
        is_dup = exact or prob >= threshold
        gear_used = "S0_fallback"
        best_match = best
        scores = {int(c["number"]): float(c["score"]) for c in raw_candidates}
        result_dict = {
            "is_duplicate": is_dup,
            "best_match": best_match,
            "probability": prob,
            "candidates_screened": len(raw_candidates),
            "gear_used": gear_used,
            "model": MODEL_SLUG_JEV_1_16_0 or None,
            "scores": {str(k): v for k, v in scores.items()},
            "bypassed": bool(allow_duplicate),
        }

    if is_dup and not allow_duplicate:
        match_num = best_match.get("number") if isinstance(best_match, Mapping) else "?"
        match_title = best_match.get("title") if isinstance(best_match, Mapping) else ""
        match_url = best_match.get("url") if isinstance(best_match, Mapping) else ""
        url_part = f" ({match_url})" if match_url else ""
        raise DuplicateIssueError(
            f"Gear 1 dedup ({gear_used}) blocked duplicate issue create: matches "
            f"#{match_num} '{match_title}'{url_part} (score={prob:.2f}). "
            f"Reuse the existing issue or pass --allow-duplicate to override.",
            best_match=best_match if isinstance(best_match, Mapping) else None,
            probability=prob,
            gear_used=gear_used,
            scores=scores,
        )

    return result_dict


def assess_atomicity_and_priority(
    title: str,
    body: str,
    *,
    jev_fn: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None = None,
) -> dict[str, Any]:
    """Fail-open Gear 1 atomicity & priority advisory via ``gh_portal`` (hosted Jev 1.16.0)."""
    portal = _load_gh_portal()
    if portal is None or not hasattr(portal, "score_atomicity_and_priority_jev"):
        return {
            "priority": "p1",
            "priority_probabilities": {},
            "is_atomic": True,
            "atomicity_probability": 0.0,
            "gear_used": "S0_unavailable",
            "error": "gh_portal_unavailable",
        }
    try:
        res = portal.score_atomicity_and_priority_jev(title, body, jev_fn=jev_fn)
        return res.to_dict()
    except Exception as exc:
        return {
            "priority": "p1",
            "priority_probabilities": {},
            "is_atomic": True,
            "atomicity_probability": 0.0,
            "gear_used": "S0_fallback",
            "error": f"{type(exc).__name__}: {exc}",
        }
