"""Anti-slop prose auditor and deterministic repair gate (pure Python stdlib)."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fractalpus.humanizer.receipt_density_gate import (
    ReceiptDensityVerdict,
    evaluate_receipt_density,
)

__all__ = [
    "METAPHOR_FAMILIES",
    "ProseSlopAuditor",
    "ReceiptDensityVerdict",
    "audit_mobile_scannable_prose",
    "audit_prose_slop",
    "audit_s0_leaks_only",
    "audit_source_grounding",
    "audit_taste_jev_s1",
    "enforce_anti_slop_gate",
    "evaluate_receipt_density",
    "gate_podcast_turn",
    "repair_slop_deterministic",
    "resolve_jev_model_slug",
]


def resolve_jev_model_slug() -> str:
    """Resolve hosted Jev model slug via SSOT config loader (no hardcoded literals)."""
    try:
        from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

        if isinstance(MODEL_SLUG_JEV_1_16_0, str) and MODEL_SLUG_JEV_1_16_0.strip():
            return MODEL_SLUG_JEV_1_16_0.strip()
    except (ImportError, AttributeError, KeyError, TypeError, ValueError):
        pass
    try:
        from fractalpus.config_loader import resolve_jev_config

        cfg = resolve_jev_config()
        model = cfg.get("model") if isinstance(cfg, Mapping) else None
        if isinstance(model, str) and model.strip():
            return model.strip()
    except (ImportError, AttributeError, KeyError, TypeError, ValueError):
        pass
    from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

    return str(HOSTED_JEV_MODEL_ID)

METAPHOR_FAMILIES: dict[str, tuple[str, ...]] = {
    "kitchen": (
        "head chef",
        "line cook",
        "prep station",
        "ticket rail",
        "expediter",
        "kitchen",
        "chef",
    ),
    "pit_crew": (
        "race engineer",
        "wheel-gun",
        "wheel gun",
        "pit crew",
        "pit stop",
        "pit bay",
        "pit lane",
        "lollipop",
    ),
    "seagull": (
        "seagull",
        "flock",
    ),
    "symphony": (
        "symphony",
        "orchestra",
        "conductor",
        "baton",
    ),
    "assembly_line": (
        "assembly line",
        "factory floor",
        "conveyor belt",
    ),
}

_SECRET_TOKEN_RE = re.compile(
    r"(?:BEGIN [A-Z ]*PRIVATE KEY[\s\S]*?END [A-Z ]*PRIVATE KEY|"
    r"\bsk-(?:or-v1-)?[A-Za-z0-9_-]{12,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b|"
    r"\bAIza[A-Za-z0-9_-]{12,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|"
    r"\bBearer\s+[A-Za-z0-9._-]{12,}\b)"
)

_WORD_RE = re.compile(r"[A-Za-z0-9_'-]+")
_CHAPTER_HEADING_RE = re.compile(r"^##\s+(.+)$")

_CONTRAST_RE = re.compile(
    r"(?:"
    r"\b(?:that's|that is|it's|it is)\s+not\b[^.!?\n]{1,80}[,;\u2014-]+\s*(?:that's|that is|it's|it is)\b"
    r"|\bnot\s+(?:(?:just|merely|simply)\s+)?(?:a|an|about)\b[^.!?\n]{1,120}\b(?:it's|it is|that's|that is)\b"
    r"|\b(?:isn't|is not)\s+just\s+(?:a|an|about)\b[^.!?\n]{1,120}"
    r"|\bless\s+about\b[^.!?\n]{1,80}\band\s+more\s+about\b[^.!?\n]{1,80}"
    r")",
    re.IGNORECASE,
)

_SYCOPHANT_FILLER_GROUP = (
    r"(?:Right|Exactly|Spot on|Bingo|Totally|100 percent|One hundred percent|"
    r"Absolutely|And I love that|I love that|That's a great question|"
    r"Great question|That's such a great point|Great point|"
    r"Couldn't agree more|You nailed it)"
)

_SPEAKER_PREFIX_PART = (
    r"(?:-\s*)?(?:\*\*)?(?:\[)?"
    r"(?:[A-Z][A-Za-z0-9'.-]*(?:\s+[A-Z][A-Za-z0-9'.-]*){0,3})"
    r"(?:\])?(?:\*\*)?:(?:\*\*)?\s*(?:\*\*)?"
)

_EMPTY_SPEAKER_TURN_RE = re.compile(rf"^{_SPEAKER_PREFIX_PART}$")

_SYCOPHANT_OPENER_RE = re.compile(
    rf"^{_SPEAKER_PREFIX_PART}"
    rf"{_SYCOPHANT_FILLER_GROUP}(?:[.!,\s\u2014-]|$)",
    re.IGNORECASE,
)

_SYCOPHANT_STRIP_RE = re.compile(
    rf"^({_SPEAKER_PREFIX_PART})"
    rf"{_SYCOPHANT_FILLER_GROUP}[.!,\s\u2014-]+",
    re.IGNORECASE,
)

_SYCOPHANT_ONLY_RE = re.compile(
    rf"^({_SPEAKER_PREFIX_PART})"
    rf"{_SYCOPHANT_FILLER_GROUP}[.!,\s\u2014-]*$",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FENCE_RE = re.compile(r"```")
_INLINE_BACKTICK_RE = re.compile(r"`[^`]*`|`")
_WIN_USER_PATH_RE = re.compile(
    r"[A-Za-z]:\\Users\\(?:[^\\\"'`\r\n]+\\)+[^\s\\\"'`\r\n]+|[A-Za-z]:\\Users\\[^\\\s\"'`]+"
)
_POSIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'`]+(?:/[^\s\"'`]+)*")
_REPO_PATH_RE = re.compile(
    r"\b(?:fractalpus|tests|scripts|hooks|pcp)/[A-Za-z0-9_./-]+\.(?:py|rs|ts|js|md|json|toml|yml|yaml|blood)\b"
)
_HEX_SHA_RE = re.compile(
    r"\b(?:deadbeef|(?=[\da-f]{7,40}\b)(?:[0-9]+[a-f]|[a-f]+[0-9])[0-9a-f]*)\b",
    re.IGNORECASE,
)

_METAPHOR_PATTERNS: dict[str, re.Pattern[str]] = {
    family: re.compile(
        r"\b(?:" + "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True)) + r")\b",
        re.IGNORECASE,
    )
    for family, terms in METAPHOR_FAMILIES.items()
}

_LEAK_CHECKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_token", _SECRET_TOKEN_RE),
    ("url", _URL_RE),
    ("code_fence", _FENCE_RE),
    ("inline_backtick", _INLINE_BACKTICK_RE),
    ("user_path_windows", _WIN_USER_PATH_RE),
    ("user_path_posix", _POSIX_USER_PATH_RE),
    ("repo_path", _REPO_PATH_RE),
    ("hex_sha", _HEX_SHA_RE),
)

_TREE_SIM_PR_ISSUE_RE = re.compile(
    r"\b(?:PR|pull\s+request|issue|ticket)\s*#?\d{2,6}\b",
    re.IGNORECASE,
)
_TREE_SIM_CLI_FLAG_RE = re.compile(r"(?<!\w)--[a-z][a-z0-9-]{1,}\b")
_TREE_SIM_ENV_VAR_RE = re.compile(
    r"(?:\$PATH\b|%PATH%|\b(?:PYTHONPATH|LD_LIBRARY_PATH|DYLD_LIBRARY_PATH|CONDA_PREFIX|VIRTUAL_ENV)\b"
    r"|\b(?:on|in)\s+PATH\b|\bPATH\s+(?:variable|env(?:ironment)?)\b)"
)
_TREE_SIM_PKG_PATH_RE = re.compile(
    r"(?:/opt/homebrew(?:/[^\s\"'`]+)*|/usr/local/bin(?:/[^\s\"'`]+)*"
    r"|\bsite-packages\b|\bnode_modules\b|\b(?:miniforge3|miniconda3)/envs(?:/[^\s\"'`]+)*)"
)

_TREE_SIMULATOR_CHECKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("raw_pr_issue_ref", _TREE_SIM_PR_ISSUE_RE),
    ("cli_flag", _TREE_SIM_CLI_FLAG_RE),
    ("env_var", _TREE_SIM_ENV_VAR_RE),
    ("pkg_manager_path", _TREE_SIM_PKG_PATH_RE),
)

_REPAIR_CONTRAST_THAT_IS_RE = re.compile(
    r"\b(that's|that is|it's|it is)\s+not\b[^.!?\n]{1,80}[,;\u2014-]+\s*(?:that's|that is|it's|it is)\s+",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_NOT_JUST_RE = re.compile(
    r"\bnot\s+(?:(?:just|merely|simply)\s+)?(?:a|an|about)\b[^.!?\n]{1,120}\b(?:it's|it is|that's|that is)\s+",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_ISNT_JUST_RE = re.compile(
    r"\b(?:isn't|is not)\s+just\s+(?:a|an|about)\b",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_LESS_MORE_RE = re.compile(
    r"\bless\s+about\b[^.!?\n]{1,80}\band\s+more\s+about\s+",
    re.IGNORECASE,
)


def _snippet(line: str, limit: int = 140) -> str:
    stripped = line.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def _detect_metaphor_families(text: str) -> set[str]:
    found: set[str] = set()
    if not text:
        return found
    for family, pattern in _METAPHOR_PATTERNS.items():
        if pattern.search(text):
            found.add(family)
    return found


def audit_prose_slop(
    text: str,
    *,
    max_contrast_per_3k: int = 1,
    max_sycophant_per_3k: int = 1,
    max_metaphor_reuse_chapters: int = 1,
    strict_zero: bool = False,
) -> dict[str, Any]:
    """Audit prose/podcast scripts for AI slop clichés, sycophancy, metaphor reuse, and leaks."""
    content = text or ""
    lines = content.splitlines()
    word_count = len(_WORD_RE.findall(content))

    findings: list[dict[str, Any]] = []
    contrast_count = 0
    sycophant_count = 0
    metaphor_repetition_count = 0
    leaked_artifact_count = 0
    tree_simulator_minutiae_count = 0

    current_chapter = "Chapter 1"
    current_chapter_idx = 0
    seen_headings = False
    metaphor_chapters: dict[str, set[int]] = {family: set() for family in METAPHOR_FAMILIES}

    for line_no, raw_line in enumerate(lines, start=1):
        heading_match = _CHAPTER_HEADING_RE.match(raw_line.strip())
        if heading_match:
            if seen_headings or line_no > 1:
                current_chapter_idx += 1
            seen_headings = True
            current_chapter = heading_match.group(1).strip()

        for match in _CONTRAST_RE.finditer(raw_line):
            contrast_count += 1
            findings.append(
                {
                    "kind": "contrast_not_x_its_y",
                    "line_number": line_no,
                    "chapter": current_chapter,
                    "snippet": _snippet(raw_line),
                    "detail": f"Contrastive cliché detected: {match.group(0)!r}",
                }
            )

        if _SYCOPHANT_OPENER_RE.match(raw_line.strip()):
            sycophant_count += 1
            findings.append(
                {
                    "kind": "sycophant_opener",
                    "line_number": line_no,
                    "chapter": current_chapter,
                    "snippet": _snippet(raw_line),
                    "detail": "Sycophant filler opener detected at turn start.",
                }
            )

        for family, pattern in _METAPHOR_PATTERNS.items():
            hit = pattern.search(raw_line)
            if not hit:
                continue
            chapters_for_family = metaphor_chapters[family]
            if (
                current_chapter_idx not in chapters_for_family
                and len(chapters_for_family) < max_metaphor_reuse_chapters
            ):
                chapters_for_family.add(current_chapter_idx)
            elif (
                current_chapter_idx not in chapters_for_family
                or len(chapters_for_family) > max_metaphor_reuse_chapters
            ):
                metaphor_repetition_count += 1
                findings.append(
                    {
                        "kind": "metaphor_repetition",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": (
                            f"Metaphor family '{family}' reused beyond allowed "
                            f"{max_metaphor_reuse_chapters} chapter(s) via '{hit.group(0)}'."
                        ),
                    }
                )

        seen_leak_spans: set[tuple[str, str]] = set()
        line_for_backticks = _FENCE_RE.sub("", raw_line)
        for leak_name, pattern in _LEAK_CHECKS:
            target_line = line_for_backticks if leak_name == "inline_backtick" else raw_line
            for match in pattern.finditer(target_line):
                matched_text = match.group(0)
                if leak_name == "inline_backtick" and "`" not in matched_text:
                    continue
                dedupe_key = (leak_name, matched_text)
                if dedupe_key in seen_leak_spans:
                    continue
                seen_leak_spans.add(dedupe_key)
                leaked_artifact_count += 1
                findings.append(
                    {
                        "kind": "leaked_artifact",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": f"Leaked {leak_name}: {matched_text!r}",
                    }
                )

        seen_tree_spans: set[tuple[str, str]] = set()
        for tree_name, pattern in _TREE_SIMULATOR_CHECKS:
            for match in pattern.finditer(raw_line):
                matched_text = match.group(0)
                dedupe_key = (tree_name, matched_text)
                if dedupe_key in seen_tree_spans:
                    continue
                seen_tree_spans.add(dedupe_key)
                tree_simulator_minutiae_count += 1
                findings.append(
                    {
                        "kind": "tree_simulator_minutiae",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": f"Tree-simulator minutiae ({tree_name}): {matched_text!r}",
                    }
                )

    chapter_count = (current_chapter_idx + 1) if content.strip() else 0
    buckets = max(1, math.ceil(word_count / 3000))
    allowed_contrast = 0 if strict_zero else buckets * max_contrast_per_3k
    allowed_sycophant = 0 if strict_zero else buckets * max_sycophant_per_3k

    reasons: list[str] = []
    if contrast_count > allowed_contrast:
        reasons.append(f"contrast_not_x_its_y_count={contrast_count} exceeds max={allowed_contrast}")
    if sycophant_count > allowed_sycophant:
        reasons.append(f"sycophant_opener_count={sycophant_count} exceeds max={allowed_sycophant}")
    if metaphor_repetition_count > 0:
        reasons.append(f"metaphor_repetition_count={metaphor_repetition_count} exceeds max=0")
    if leaked_artifact_count > 0:
        reasons.append(f"leaked_artifact_count={leaked_artifact_count} exceeds max=0")
    if tree_simulator_minutiae_count > 0:
        reasons.append(
            f"tree_simulator_minutiae_count={tree_simulator_minutiae_count} exceeds max=0"
        )

    total_slop_findings = (
        contrast_count
        + sycophant_count
        + metaphor_repetition_count
        + leaked_artifact_count
        + tree_simulator_minutiae_count
    )
    return {
        "ok": len(reasons) == 0,
        "word_count": word_count,
        "chapter_count": chapter_count,
        "contrast_not_x_its_y_count": contrast_count,
        "sycophant_opener_count": sycophant_count,
        "metaphor_repetition_count": metaphor_repetition_count,
        "leaked_artifact_count": leaked_artifact_count,
        "tree_simulator_minutiae_count": tree_simulator_minutiae_count,
        "total_slop_findings": total_slop_findings,
        "findings": findings,
        "reasons": reasons,
    }


def _repo_path_to_stem(match: re.Match[str]) -> str:
    path_str = match.group(0)
    filename = path_str.rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0]
    return stem.replace("_", " ")


def _capitalize_first_alpha(value: str) -> str:
    for idx, ch in enumerate(value):
        if ch.isalpha():
            return value[:idx] + ch.upper() + value[idx + 1 :]
    return value


def _repair_line_artifacts(line: str) -> str:
    out = _WIN_USER_PATH_RE.sub("", line)
    out = _POSIX_USER_PATH_RE.sub("", out)
    out = _URL_RE.sub("", out)
    out = _REPO_PATH_RE.sub(_repo_path_to_stem, out)
    out = _HEX_SHA_RE.sub("", out)
    out = out.replace("`", "")
    return out


def _repair_line_contrast(line: str) -> str:
    out = _REPAIR_CONTRAST_THAT_IS_RE.sub(lambda m: f"{m.group(1)} ", line)
    out = _REPAIR_CONTRAST_NOT_JUST_RE.sub("it is ", out)
    out = _REPAIR_CONTRAST_LESS_MORE_RE.sub("focused on ", out)
    out = _REPAIR_CONTRAST_ISNT_JUST_RE.sub("is a", out)
    # Collapse accidental double articles from `is a a` / `is a an` / `is a about`
    out = re.sub(r"\bis a\s+(an|a|about)\b", r"is \1", out, flags=re.IGNORECASE)
    return out


def _repair_line_sycophant(line: str) -> str:
    stripped = line.lstrip()
    leading_ws = line[: len(line) - len(stripped)]
    match = _SYCOPHANT_STRIP_RE.match(stripped)
    if match:
        prefix = match.group(1)
        remainder = _capitalize_first_alpha(stripped[match.end() :].lstrip())
        if not remainder:
            return ""
        return f"{leading_ws}{prefix}{remainder}"
    only_match = _SYCOPHANT_ONLY_RE.match(stripped)
    if only_match:
        return ""
    return line


def audit_s0_leaks_only(
    text: str,
    *,
    locked_facts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Pure S0 deterministic leak-only gate: secrets, paths, URLs, fences, SHAs, and locked facts."""
    content = text or ""
    lines = content.splitlines()
    findings: list[dict[str, Any]] = []
    secret_count = 0
    leaked_artifact_count = 0

    for line_no, raw_line in enumerate(lines, start=1):
        for match in _SECRET_TOKEN_RE.finditer(raw_line):
            secret_count += 1
            findings.append(
                {
                    "kind": "secret_leak",
                    "line_number": line_no,
                    "snippet": _snippet(raw_line),
                    "detail": "Potential secret/token detected in output.",
                }
            )
        seen_leak_spans: set[tuple[str, str]] = set()
        line_for_backticks = _FENCE_RE.sub("", raw_line)
        for leak_name, pattern in _LEAK_CHECKS:
            target_line = line_for_backticks if leak_name == "inline_backtick" else raw_line
            for match in pattern.finditer(target_line):
                matched_text = match.group(0)
                if leak_name == "inline_backtick" and "`" not in matched_text:
                    continue
                dedupe_key = (leak_name, matched_text)
                if dedupe_key in seen_leak_spans:
                    continue
                seen_leak_spans.add(dedupe_key)
                leaked_artifact_count += 1
                findings.append(
                    {
                        "kind": "leaked_artifact",
                        "line_number": line_no,
                        "snippet": _snippet(raw_line),
                        "detail": f"Leaked {leak_name}: {matched_text!r}",
                    }
                )

    missing_facts: list[str] = []
    if locked_facts:
        for fact in locked_facts:
            token = str(fact or "").strip()
            if token and token not in content:
                missing_facts.append(token)
                findings.append(
                    {
                        "kind": "missing_locked_fact",
                        "line_number": 1,
                        "snippet": token,
                        "detail": f"Claim-locked fact missing verbatim: {token!r}",
                    }
                )

    reasons: list[str] = []
    if secret_count > 0:
        reasons.append(f"secret_leak_count={secret_count} exceeds max=0")
    if leaked_artifact_count > 0:
        reasons.append(f"leaked_artifact_count={leaked_artifact_count} exceeds max=0")
    if missing_facts:
        reasons.append(f"missing_locked_facts={len(missing_facts)}")

    return {
        "ok": len(reasons) == 0,
        "gate": "s0_leaks_only",
        "secret_leak_count": secret_count,
        "leaked_artifact_count": leaked_artifact_count,
        "missing_locked_facts": missing_facts,
        "findings": findings,
        "reasons": reasons,
    }


def audit_taste_jev_s1(
    text: str,
    *,
    jev_fn: Callable[..., Any] | None = None,
    mode: str = "auto",
    deterministic: bool = False,
) -> dict[str, Any]:
    """S1 hosted Jev Noul taste check replacing hardcoded regex metaphor substitution."""
    model_slug = resolve_jev_model_slug()
    normalized_mode = (mode or "auto").strip().lower()
    if (
        deterministic or normalized_mode in {"offline", "deterministic"}
    ) and jev_fn is None:
        return {
            "ok": True,
            "status": "skipped",
            "backend": "offline_deterministic",
            "model": model_slug,
            "hosted_jev_invoked": False,
            "reason": "deterministic_mode",
            "taste_flags": [],
        }

    questions: list[dict[str, str]] = [
        {
            "id": "stale_or_mixed_metaphors",
            "type": "noul",
            "instructions": (
                "Does this prose recycle stale clichés, mixed metaphors, or robotic "
                "template phrasing that would annoy a careful human reader?"
            ),
        },
        {
            "id": "natural_human_voice",
            "type": "noul",
            "instructions": (
                "Does this prose read like sharp, natural, un-sycophantic human writing?"
            ),
        },
    ]

    if jev_fn is not None:
        try:
            raw = jev_fn(text, {"mode": normalized_mode, "model": model_slug, "questions": questions})
            payload = dict(raw) if isinstance(raw, Mapping) else {}
            stale_val = payload.get("stale_or_mixed_metaphors")
            natural_val = payload.get("natural_human_voice")
            taste_flags: list[str] = []
            if stale_val is True or (isinstance(stale_val, (int, float)) and not isinstance(stale_val, bool) and float(stale_val) >= 0.70):
                taste_flags.append("stale_or_mixed_metaphors")
            if natural_val is False or (isinstance(natural_val, (int, float)) and not isinstance(natural_val, bool) and float(natural_val) <= 0.30):
                taste_flags.append("unnatural_voice")
            return {
                "ok": len(taste_flags) == 0,
                "status": "ok",
                "backend": "custom_jev_fn",
                "model": model_slug,
                "hosted_jev_invoked": True,
                "answer": payload,
                "taste_flags": taste_flags,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": True,
                "status": "error",
                "backend": "custom_jev_fn",
                "model": model_slug,
                "hosted_jev_invoked": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "taste_flags": [],
            }

    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

        decision = ask_s1_pack(
            {"excerpt": (text or "")[:6000]},
            questions,
            caller_scope="fractalpus.humanizer.anti_slop_prose_gate",
        )
        status = str(getattr(decision, "status", "error"))
        answer = getattr(decision, "answer", None)
        taste_flags = []
        if isinstance(answer, Mapping):
            stale_val = answer.get("stale_or_mixed_metaphors")
            if stale_val is True or (isinstance(stale_val, (int, float)) and not isinstance(stale_val, bool) and float(stale_val) >= 0.70):
                taste_flags.append("stale_or_mixed_metaphors")
        return {
            "ok": len(taste_flags) == 0,
            "status": status,
            "backend": "hosted_jev",
            "model": str(getattr(decision, "answered_model", None) or model_slug),
            "hosted_jev_invoked": status == "ok",
            "reason": getattr(decision, "skipped_reason", None),
            "answer": answer,
            "taste_flags": taste_flags,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": True,
            "status": "error",
            "backend": "hosted_jev",
            "model": model_slug,
            "hosted_jev_invoked": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "taste_flags": [],
        }


def _repair_line_tree_simulator(line: str) -> str:
    out = _TREE_SIM_PR_ISSUE_RE.sub("", line)
    out = _TREE_SIM_CLI_FLAG_RE.sub("", out)
    out = _TREE_SIM_ENV_VAR_RE.sub("the environment", out)
    out = _TREE_SIM_PKG_PATH_RE.sub("the local environment", out)
    return out


def repair_slop_deterministic(
    text: str,
    *,
    retired_metaphors: set[str] | None = None,
) -> str:
    """Apply deterministic S0 leak/artifact cleanup only (no regex metaphor word-swaps)."""
    del retired_metaphors  # Metaphor taste is evaluated via S1 hosted Jev (`audit_taste_jev_s1`).
    if not text:
        return ""
    repaired_lines: list[str] = []
    in_fence = False
    for raw_line in text.splitlines():
        if raw_line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = _repair_line_artifacts(raw_line)
        line = _repair_line_tree_simulator(line)
        line = _repair_line_sycophant(line)
        line = _repair_line_contrast(line)
        line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
        if raw_line.strip() and (not line.strip() or _EMPTY_SPEAKER_TURN_RE.match(line.strip())):
            continue
        repaired_lines.append(line)
    result = "\n".join(repaired_lines)
    if text.endswith("\n") and result:
        result += "\n"
    return result


def _count_finding_kinds(findings: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for finding in findings:
        kind = str(finding.get("kind", "unknown"))
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def enforce_anti_slop_gate(
    text: str,
    *,
    auto_repair: bool = True,
    strict_zero: bool = False,
    max_contrast_per_3k: int = 1,
    max_sycophant_per_3k: int = 1,
    max_metaphor_reuse_chapters: int = 1,
) -> dict[str, Any]:
    """Audit text with ``audit_prose_slop``, optionally auto-repair, and return a provenance receipt."""
    content = text or ""
    initial_audit = audit_prose_slop(
        content,
        max_contrast_per_3k=max_contrast_per_3k,
        max_sycophant_per_3k=max_sycophant_per_3k,
        max_metaphor_reuse_chapters=max_metaphor_reuse_chapters,
        strict_zero=strict_zero,
    )
    flagged_jargon_slop_count = int(initial_audit["total_slop_findings"])

    if auto_repair and flagged_jargon_slop_count > 0:
        final_text = repair_slop_deterministic(content)
        final_audit = audit_prose_slop(
            final_text,
            max_contrast_per_3k=max_contrast_per_3k,
            max_sycophant_per_3k=max_sycophant_per_3k,
            max_metaphor_reuse_chapters=max_metaphor_reuse_chapters,
            strict_zero=strict_zero,
        )
    else:
        final_text = content
        final_audit = initial_audit

    before_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    after_sha256 = hashlib.sha256(final_text.encode("utf-8")).hexdigest()
    remaining_slop_count = int(final_audit["total_slop_findings"])

    rewrite_provenance = {
        "rewritten": bool(final_text != content),
        "auto_repair_enabled": bool(auto_repair),
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "initial_finding_count": flagged_jargon_slop_count,
        "remaining_finding_count": remaining_slop_count,
        "resolved_finding_count": max(0, flagged_jargon_slop_count - remaining_slop_count),
        "initial_finding_kinds": _count_finding_kinds(initial_audit["findings"]),
        "remaining_finding_kinds": _count_finding_kinds(final_audit["findings"]),
    }

    return {
        "schema": "AntiSlopGateReceiptV1",
        "ok": bool(final_audit["ok"]),
        "status": "passed" if final_audit["ok"] else "failed",
        "flagged_jargon_slop_count": flagged_jargon_slop_count,
        "remaining_slop_count": remaining_slop_count,
        "rewrite_provenance": rewrite_provenance,
        "initial_audit": initial_audit,
        "final_audit": final_audit,
        "reasons": list(final_audit["reasons"]),
        "text": final_text,
    }


def gate_podcast_turn(
    speaker: str,
    text: str,
    *,
    auto_repair: bool = True,
    strict_zero: bool = False,
) -> dict[str, Any]:
    """Gate a single podcast speaker turn and return an anti-slop receipt with ``speaker``."""
    speaker_label = (speaker or "").strip()
    formatted = f"{speaker_label}: {text}" if speaker_label else (text or "")
    receipt = enforce_anti_slop_gate(
        formatted,
        auto_repair=auto_repair,
        strict_zero=strict_zero,
    )
    if speaker_label:
        prefix = f"{speaker_label}:"
        out_text = str(receipt["text"])
        if out_text.startswith(prefix):
            receipt["text"] = out_text[len(prefix) :].lstrip()
    receipt["speaker"] = speaker
    return receipt


class ProseSlopAuditor:
    """Stateful auditor wrapper around ``audit_prose_slop`` and deterministic repair."""

    def __init__(
        self,
        *,
        max_contrast_per_3k: int = 1,
        max_sycophant_per_3k: int = 1,
        max_metaphor_reuse_chapters: int = 1,
        strict_zero: bool = False,
    ) -> None:
        self.max_contrast_per_3k = max_contrast_per_3k
        self.max_sycophant_per_3k = max_sycophant_per_3k
        self.max_metaphor_reuse_chapters = max_metaphor_reuse_chapters
        self.strict_zero = strict_zero

    def audit(self, text: str, **overrides: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "max_contrast_per_3k": self.max_contrast_per_3k,
            "max_sycophant_per_3k": self.max_sycophant_per_3k,
            "max_metaphor_reuse_chapters": self.max_metaphor_reuse_chapters,
            "strict_zero": self.strict_zero,
        }
        params.update(overrides)
        return audit_prose_slop(text, **params)

    def detect_metaphor_families(self, text: str) -> set[str]:
        return _detect_metaphor_families(text)

    def repair_deterministic(
        self,
        text: str,
        *,
        retired_metaphors: set[str] | None = None,
    ) -> str:
        return repair_slop_deterministic(text, retired_metaphors=retired_metaphors)


_TIMELINE_CLAIM_RE = re.compile(
    r"(?:"
    r"\bfor\s+(?:weeks|months|years)\b"
    r"|\bsix\s+months(?:\s+out)?\b"
    r"|\bcrunch\s+weeks?\b"
    r"|\bevery\s+(?:week|month|year)\b"
    r"|\b(?:several|many|multiple|a\s+few|\d+|two|three|four|five|six|seven|eight|nine|ten)\s+(?:weeks|months|years)\b"
    r"|\bover\s+(?:the\s+past\s+)?(?:weeks|months|years)\b"
    r")",
    re.IGNORECASE,
)

_CURRENCY_UNIT_WORDS = r"(?:USD|dollars?|bucks|cents|EUR|GBP|euros?|pounds?)"
_NUM_WITH_OPT_SUFFIX = r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(K|M|B|thousand|million|billion)?\b"

_SOURCE_CURRENCY_PREFIX_RE = re.compile(
    rf"\$\s*{_NUM_WITH_OPT_SUFFIX}",
    re.IGNORECASE,
)
_SOURCE_CURRENCY_SUFFIX_RE = re.compile(
    rf"\b{_NUM_WITH_OPT_SUFFIX}\s*{_CURRENCY_UNIT_WORDS}\b",
    re.IGNORECASE,
)
_SOURCE_CURRENCY_RANGE_RE = re.compile(
    rf"\b(\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?)\s*(K|M|B|thousand|million|billion)?\b"
    rf"\s*(?:to|-|\u2013|\u2014)\s*\$?\s*"
    rf"(\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?)\s*(K|M|B|thousand|million|billion)?\b"
    rf"\s*{_CURRENCY_UNIT_WORDS}\b",
    re.IGNORECASE,
)
_GENERIC_NUMBER_RE = re.compile(
    r"(?P<prefix>\$\s*)?(?P<num>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
    r"(?P<suffix>\s*(?:K|M|B|thousand|million|billion)\b)?",
    re.IGNORECASE,
)
_TRAILING_CURRENCY_RE = re.compile(
    rf"^\s*{_CURRENCY_UNIT_WORDS}\b",
    re.IGNORECASE,
)
_TRAILING_CURRENCY_RANGE_RE = re.compile(
    rf"^\s*(?:to|-|\u2013|\u2014)\s*\$?\s*"
    rf"(?:\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?)\s*(?:K|M|B|thousand|million|billion)?\b"
    rf"\s*{_CURRENCY_UNIT_WORDS}\b",
    re.IGNORECASE,
)
_TRAILING_NON_CURRENCY_WORD_RE = re.compile(r"^\s+[A-Za-z]")

_ANCHOR_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "this",
        "that",
        "these",
        "those",
        "with",
        "from",
        "into",
        "over",
        "under",
        "about",
        "after",
        "before",
        "when",
        "where",
        "what",
        "which",
        "while",
        "whose",
        "chapter",
        "section",
        "overview",
        "summary",
        "introduction",
        "conclusion",
        "background",
        "details",
        "notes",
        "note",
        "also",
        "each",
        "both",
        "more",
        "most",
        "some",
        "many",
        "such",
        "here",
        "there",
        "then",
        "they",
        "their",
        "them",
        "your",
        "ours",
        "maya",
        "leo",
        "host",
        "hosts",
        "episode",
        "briefing",
        "source",
        "system",
        "systems",
    }
)

_ANCHOR_EXCLUDED_ENV_VARS: frozenset[str] = frozenset(
    {
        "path",
        "pythonpath",
        "ld_library_path",
        "dyld_library_path",
        "conda_prefix",
        "virtual_env",
    }
)

_ANCHOR_CODE_RE = re.compile(
    r"(?:"
    r"\$\d{1,3}(?:,\d{3})+(?:\.\d+)?|\$\d+(?:\.\d+)?[KMBkmb]?"
    r"|\bv\d+\.\d+(?:\.\d+)?\b"
    r"|\b[A-Z]{2,}[A-Z0-9]*-\d+[A-Za-z0-9-]*\b"
    r"|\b[A-Z]{2,5}\s+\d{3,5}\b"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|s|Hz|kHz|MHz|GHz|GB|MB|TB|%|x)\b"
    r"|\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b"
    r"|\b[A-Z]{3,}\b"
    r"|\b[A-Z][a-z]{3,}\b"
    r")"
)


def _parse_magnitude(num_str: str, suffix: str | None) -> float | None:
    try:
        base = float(num_str.replace(",", ""))
    except ValueError:
        return None
    if not suffix:
        return base
    s = suffix.strip().lower()
    if s in {"k", "thousand"}:
        return base * 1_000.0
    if s in {"m", "million"}:
        return base * 1_000_000.0
    if s in {"b", "billion"}:
        return base * 1_000_000_000.0
    return base


def _extract_source_only_currency_values(source_text: str) -> list[float]:
    currency_spans: list[tuple[int, int]] = []
    currency_vals: list[float] = []

    def _record(val: float | None, span: tuple[int, int]) -> None:
        currency_spans.append(span)
        if val is not None and val >= 100.0:
            currency_vals.append(val)

    for m in _SOURCE_CURRENCY_PREFIX_RE.finditer(source_text):
        _record(_parse_magnitude(m.group(1), m.group(2)), m.span())
    for m in _SOURCE_CURRENCY_SUFFIX_RE.finditer(source_text):
        _record(_parse_magnitude(m.group(1), m.group(2)), m.span())
    for m in _SOURCE_CURRENCY_RANGE_RE.finditer(source_text):
        _record(_parse_magnitude(m.group(1), m.group(2)), m.span())
        _record(_parse_magnitude(m.group(3), m.group(4)), m.span())

    if not currency_vals:
        return []

    non_currency_vals: list[float] = []
    for m in _GENERIC_NUMBER_RE.finditer(source_text):
        if m.group("prefix"):
            continue
        start, end = m.span()
        if any(cs <= start and end <= ce for cs, ce in currency_spans):
            continue
        val = _parse_magnitude(m.group("num"), m.group("suffix"))
        if val is not None:
            non_currency_vals.append(val)

    source_only: list[float] = []
    for cv in currency_vals:
        if any(math.isclose(cv, ncv, rel_tol=1e-6, abs_tol=1e-6) for ncv in non_currency_vals):
            continue
        if not any(math.isclose(cv, existing, rel_tol=1e-6, abs_tol=1e-6) for existing in source_only):
            source_only.append(cv)
    return source_only


def _extract_source_anchors(text: str, title: str = "") -> list[str]:
    combined = f"{title}\n{text}" if title else text
    anchors: list[str] = []
    seen_lower: set[str] = set()
    for m in _ANCHOR_CODE_RE.finditer(combined):
        token = re.sub(r"\s+", " ", m.group(0)).strip()
        if not token:
            continue
        low = token.lower()
        if low in _ANCHOR_STOPWORDS or low in _ANCHOR_EXCLUDED_ENV_VARS:
            continue
        if low in seen_lower:
            continue
        seen_lower.add(low)
        anchors.append(token)
        if len(anchors) >= 15:
            break
    return anchors


def _anchor_matches_text(anchor: str, haystack: str) -> bool:
    if not anchor or not haystack:
        return False
    low_hay = haystack.lower()
    low_anc = anchor.lower()
    if low_anc in low_hay:
        return True

    # Hyphen/space normalization (e.g., EIP-1967 <-> EIP 1967)
    norm_anc = re.sub(r"[-_]+", " ", low_anc)
    norm_hay = re.sub(r"[-_]+", " ", low_hay)
    if norm_anc in norm_hay:
        return True

    # Issue/PR numbers (#3048 -> 3048)
    if (
        low_anc.startswith("#")
        and low_anc[1:].isdigit()
        and re.search(rf"\b{re.escape(low_anc[1:])}\b", low_hay)
    ):
        return True

    # Version numbers (v5.2.0 -> version 5.2 / 5.2.0 / 5.2)
    ver_m = re.match(r"^v(\d+\.\d+)(?:\.0)?$", low_anc)
    if ver_m:
        short_ver = ver_m.group(1)
        if short_ver in low_hay:
            return True

    # Currency equivalents ($58,000 <-> $58K / 58,000 / 58K / 58 thousand)
    cur_m = re.match(r"^\$(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)([kmb])?$", low_anc)
    if cur_m:
        val = _parse_magnitude(cur_m.group(1), cur_m.group(2))
        if val is not None:
            for nm in _GENERIC_NUMBER_RE.finditer(haystack):
                cand = _parse_magnitude(nm.group("num"), nm.group("suffix"))
                if cand is not None and math.isclose(val, cand, rel_tol=1e-6, abs_tol=1e-6):
                    return True

    # Unit spacing (12ms <-> 12 ms)
    unit_m = re.match(r"^(\d+(?:\.\d+)?)\s*([a-z%]+)$", low_anc)
    return bool(
        unit_m
        and re.search(
            rf"\b{re.escape(unit_m.group(1))}\s*{re.escape(unit_m.group(2))}\b",
            low_hay,
        )
    )


def _split_script_chapters(script: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    for raw_line in (script or "").splitlines():
        m = _CHAPTER_HEADING_RE.match(raw_line.strip())
        if m:
            if cur_title or cur_lines:
                blocks.append((cur_title, "\n".join(cur_lines)))
            cur_title = m.group(1).strip()
            cur_lines = []
        else:
            cur_lines.append(raw_line)
    if cur_title or cur_lines:
        blocks.append((cur_title, "\n".join(cur_lines)))
    return blocks


def audit_source_grounding(
    script: str,
    source_text: str,
    *,
    outline: Sequence[Mapping[str, Any]] | None = None,
    min_anchor_recall: float = 0.50,
) -> dict[str, Any]:
    """Fail-closed S0 factual grounding audit against source_text."""
    src = source_text or ""
    if not src.strip():
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_source_text",
            "ungrounded_timeline_count": 0,
            "currency_unit_distortion_count": 0,
            "source_anchor_recall": 1.0,
            "min_anchor_recall": float(min_anchor_recall),
            "chapter_recalls": [],
            "jev_grounding_checked": False,
            "jev_invents_unsupported_facts_or_timelines": None,
            "findings": [],
            "reasons": [],
        }

    content = script or ""
    lines = content.splitlines()
    findings: list[dict[str, Any]] = []
    reasons: list[str] = []

    has_week_in_source = bool(re.search(r"\bweeks?\b", src, re.IGNORECASE))
    has_month_in_source = bool(re.search(r"\bmonths?\b", src, re.IGNORECASE))
    has_year_in_source = bool(re.search(r"\byears?\b", src, re.IGNORECASE))
    has_crunch_in_source = bool(re.search(r"\bcrunch\b", src, re.IGNORECASE))

    source_only_currency_vals = _extract_source_only_currency_values(src)

    ungrounded_timeline_count = 0
    currency_unit_distortion_count = 0
    current_chapter = "Chapter 1"

    for line_no, raw_line in enumerate(lines, start=1):
        heading_match = _CHAPTER_HEADING_RE.match(raw_line.strip())
        if heading_match:
            current_chapter = heading_match.group(1).strip()

        # 1. Ungrounded timeline/duration claims
        seen_timeline_spans: set[tuple[int, int]] = set()
        for m in _TIMELINE_CLAIM_RE.finditer(raw_line):
            span = m.span()
            if span in seen_timeline_spans:
                continue
            seen_timeline_spans.add(span)
            phrase = m.group(0)
            low_phrase = phrase.lower()
            ungrounded = False
            if "crunch" in low_phrase:
                ungrounded = (not has_crunch_in_source) or (not has_week_in_source)
            elif "week" in low_phrase:
                ungrounded = not has_week_in_source
            elif "month" in low_phrase:
                ungrounded = not has_month_in_source
            elif "year" in low_phrase:
                ungrounded = not has_year_in_source
            if ungrounded:
                ungrounded_timeline_count += 1
                findings.append(
                    {
                        "kind": "ungrounded_timeline_claim",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": f"Ungrounded timeline/duration phrase {phrase!r} not present in source_text.",
                    }
                )

        # 2. Currency-to-count unit distortion
        if source_only_currency_vals:
            for m in _GENERIC_NUMBER_RE.finditer(raw_line):
                if m.group("prefix"):
                    continue
                val = _parse_magnitude(m.group("num"), m.group("suffix"))
                if val is None:
                    continue
                if not any(
                    math.isclose(val, cv, rel_tol=1e-6, abs_tol=1e-6)
                    for cv in source_only_currency_vals
                ):
                    continue
                trailing = raw_line[m.end() :]
                if _TRAILING_CURRENCY_RE.match(trailing):
                    continue
                if _TRAILING_CURRENCY_RANGE_RE.match(trailing):
                    continue
                if _TRAILING_NON_CURRENCY_WORD_RE.match(trailing):
                    currency_unit_distortion_count += 1
                    findings.append(
                        {
                            "kind": "currency_unit_distortion",
                            "line_number": line_no,
                            "chapter": current_chapter,
                            "snippet": _snippet(raw_line),
                            "detail": (
                                f"Currency magnitude {m.group(0)!r} from source_text used without "
                                f"currency unit before non-currency noun."
                            ),
                        }
                    )

    # 3. Source anchor/entity recall
    chapter_recalls: list[dict[str, Any]] = []
    total_expected = 0
    total_matched = 0
    amnesia_chapters: list[str] = []

    source_outline = [
        ch
        for ch in (outline or [])
        if isinstance(ch, Mapping) and str(ch.get("source_section") or "").strip()
    ]
    if source_outline:
        script_blocks = _split_script_chapters(content)
        for idx, ch in enumerate(source_outline):
            ch_title = str(ch.get("title") or f"Chapter {idx + 1}")
            ch_source = str(ch.get("source_section") or "")
            anchors = _extract_source_anchors(ch_source, ch_title)
            if idx < len(script_blocks):
                haystack = script_blocks[idx][1]
            else:
                haystack = content
            matched = sum(1 for a in anchors if _anchor_matches_text(a, haystack))
            expected = len(anchors)
            total_expected += expected
            total_matched += matched
            ch_recall = (matched / expected) if expected > 0 else 1.0
            chapter_recalls.append(
                {
                    "chapter": ch_title,
                    "expected": expected,
                    "matched": matched,
                    "recall": round(ch_recall, 4),
                }
            )
            if expected >= 2 and matched == 0:
                amnesia_chapters.append(ch_title)
                findings.append(
                    {
                        "kind": "low_source_anchor_recall",
                        "line_number": 1,
                        "chapter": ch_title,
                        "snippet": ch_title,
                        "detail": f"Chapter '{ch_title}' matched 0/{expected} source anchors (total chapter amnesia).",
                    }
                )
    else:
        anchors = _extract_source_anchors(src)
        total_expected = len(anchors)
        total_matched = sum(1 for a in anchors if _anchor_matches_text(a, content))

    source_anchor_recall = (total_matched / total_expected) if total_expected > 0 else 1.0

    if ungrounded_timeline_count > 0:
        reasons.append(f"ungrounded_timeline_count={ungrounded_timeline_count} exceeds max=0")
    if currency_unit_distortion_count > 0:
        reasons.append(
            f"currency_unit_distortion_count={currency_unit_distortion_count} exceeds max=0"
        )
    if source_anchor_recall < float(min_anchor_recall):
        reasons.append(
            f"low_source_anchor_recall={source_anchor_recall:.4f} < min={float(min_anchor_recall):.4f}"
        )
        findings.append(
            {
                "kind": "low_source_anchor_recall",
                "line_number": 1,
                "chapter": "Overall",
                "snippet": f"recall={source_anchor_recall:.4f}",
                "detail": (
                    f"Aggregate source anchor recall {total_matched}/{total_expected} "
                    f"({source_anchor_recall:.2%}) is below minimum {float(min_anchor_recall):.2%}."
                ),
            }
        )
    elif amnesia_chapters:
        reasons.append(
            f"low_source_anchor_recall: zero anchors matched in chapter(s): {', '.join(amnesia_chapters)}"
        )

    return {
        "ok": len(reasons) == 0,
        "skipped": False,
        "ungrounded_timeline_count": ungrounded_timeline_count,
        "currency_unit_distortion_count": currency_unit_distortion_count,
        "source_anchor_recall": round(source_anchor_recall, 4),
        "min_anchor_recall": float(min_anchor_recall),
        "chapter_recalls": chapter_recalls,
        "jev_grounding_checked": False,
        "jev_invents_unsupported_facts_or_timelines": None,
        "findings": findings,
        "reasons": reasons,
    }


_JARGON_LEAK_TERMS: tuple[str, ...] = (
    "stigmergic",
    "pheromone",
    "epistemic tablet",
    "colmad",
    "mast-tagged",
    "blood s0",
    "jev s1",
    "s0 gate",
    "s1 pack",
    "s2 planner",
    "orchestrator",
    "subagent",
    "worktree",
    "smartscript",
    "circuit breaker",
    "backpressure",
    "idempotent",
    "fail-closed",
)

_JARGON_LEAK_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in sorted(_JARGON_LEAK_TERMS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

_INLINE_EXPLANATION_RE = re.compile(
    r"(?:\([^)]{3,120}\)|\b(?:meaning|means|i\.e\.|e\.g\.|aka|which is|in plain english)\b)",
    re.IGNORECASE,
)

_UNANCHORED_HEDGE_RE = re.compile(
    r"\b(?:"
    r"maybe|probably|might|could possibly|seems like|appears to|kind of|sort of|"
    r"somewhat|arguably|perhaps|i think|i guess|should hopefully|pretty much"
    r")\b",
    re.IGNORECASE,
)

_CONFIDENCE_ANCHOR_RE = re.compile(
    r"(?:"
    r"\b(?:high|medium|low)\s+confidence\b"
    r"|\b(?:hypothesis|unverified|deduction|estimate|estimated|unit_verified|live_verified|verified)\b"
    r"|\b(?:exit_code|returncode)=-?\d+\b"
    r"|#\d+\b"
    r"|\b\d+(?:\.\d+)?%"
    r"|\b(?=[\da-f]{7,40}\b)(?:[0-9]+[a-f]|[a-f]+[0-9])[0-9a-f]*\b"
    r"|\b(?:because|since|measured|observed|receipt)\b"
    r")",
    re.IGNORECASE,
)

_LIST_OR_HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+)")


def audit_mobile_scannable_prose(
    text: str,
    *,
    max_paragraph_words: int = 85,
    max_paragraph_lines: int = 6,
    max_unanchored_hedges: int = 0,
    max_jargon_leaks: int = 0,
) -> dict[str, Any]:
    """Pure-stdlib audit for jargon leaks, wall-of-text bloat, and unanchored hedging.

    Preserves punchy Founder voice (direct claims with concrete receipts/SHAs/exit codes).
    """
    content = text or ""
    lines = content.splitlines()
    findings: list[dict[str, Any]] = []

    jargon_leak_count = 0
    wall_of_text_count = 0
    unanchored_hedge_count = 0

    in_fence = False
    para_lines: list[str] = []
    para_start_line = 1

    def _flush_paragraph() -> None:
        nonlocal wall_of_text_count
        if not para_lines:
            return
        para_text = " ".join(part.strip() for part in para_lines if part.strip())
        word_count = len(_WORD_RE.findall(para_text))
        line_count = len(para_lines)
        if word_count > max_paragraph_words or line_count > max_paragraph_lines:
            wall_of_text_count += 1
            findings.append(
                {
                    "kind": "wall_of_text_bloat",
                    "line_number": para_start_line,
                    "snippet": _snippet(para_text),
                    "detail": (
                        f"Dense paragraph ({word_count} words, {line_count} lines) exceeds "
                        f"mobile-scannable bounds ({max_paragraph_words} words / {max_paragraph_lines} lines)."
                    ),
                }
            )
        para_lines.clear()

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            _flush_paragraph()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            _flush_paragraph()
            continue
        if _LIST_OR_HEADING_RE.match(raw_line):
            _flush_paragraph()
        else:
            if not para_lines:
                para_start_line = line_no
            para_lines.append(raw_line)

        if not _INLINE_EXPLANATION_RE.search(stripped):
            seen_terms: set[str] = set()
            for match in _JARGON_LEAK_RE.finditer(stripped):
                term = match.group(0).lower()
                if term in seen_terms:
                    continue
                seen_terms.add(term)
                jargon_leak_count += 1
                findings.append(
                    {
                        "kind": "jargon_leak",
                        "line_number": line_no,
                        "snippet": _snippet(stripped),
                        "detail": f"Unexplained internal jargon term detected: {match.group(0)!r}",
                    }
                )

        hedge_match = _UNANCHORED_HEDGE_RE.search(stripped)
        if hedge_match and not _CONFIDENCE_ANCHOR_RE.search(stripped):
            unanchored_hedge_count += 1
            findings.append(
                {
                    "kind": "unanchored_hedging",
                    "line_number": line_no,
                    "snippet": _snippet(stripped),
                    "detail": (
                        f"Unanchored hedge {hedge_match.group(0)!r} without explicit "
                        "confidence anchor or receipt."
                    ),
                }
            )

    _flush_paragraph()

    reasons: list[str] = []
    if jargon_leak_count > max_jargon_leaks:
        reasons.append(f"jargon_leak_count={jargon_leak_count} exceeds max={max_jargon_leaks}")
    if wall_of_text_count > 0:
        reasons.append(f"wall_of_text_count={wall_of_text_count} exceeds max=0")
    if unanchored_hedge_count > max_unanchored_hedges:
        reasons.append(
            f"unanchored_hedge_count={unanchored_hedge_count} exceeds max={max_unanchored_hedges}"
        )

    receipt_verdict = evaluate_receipt_density(content)

    return {
        "ok": len(reasons) == 0,
        "gate": "mobile_scannable_prose",
        "jargon_leak_count": jargon_leak_count,
        "wall_of_text_count": wall_of_text_count,
        "unanchored_hedge_count": unanchored_hedge_count,
        "total_findings": len(findings),
        "findings": findings,
        "reasons": reasons,
        "receipt_density": {
            "passed": receipt_verdict.passed,
            "receipt_density": receipt_verdict.receipt_density,
            "jargon_ratio": receipt_verdict.jargon_ratio,
            "offending_terms": list(receipt_verdict.offending_terms),
            "receipt_count": receipt_verdict.receipt_count,
            "word_count": receipt_verdict.word_count,
        },
    }
