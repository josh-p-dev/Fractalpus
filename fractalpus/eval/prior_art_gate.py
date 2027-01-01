# cli-only-intentional: reason=pre-existing CLI prior-art gate touched only for bare scripts.* import cleanup (#5625) expiry=2027-06-30
"""Anti-Skim Primary-Source Prior-Art Mechanism Verification Gate.

Pure Python 3.10+ stdlib core (with optional lazy S1 Jev depth check resolved
via ``fractalpus.config_loader`` — zero hardcoded model slugs).

Verifies that research/plan artifacts (``research.md``, ``plan.md``, or
``PlanContractV1`` JSON/dict) citing papers, repositories, benchmarks, or
prior-art mechanisms attach concrete primary-source receipts:
  - ``file_line``: ``path/to/file.ext:line`` or ``:start-end`` or ``#L10-L20``
  - ``commit_sha``: explicit commit/blob/tree SHA (7-40 hex chars)
  - ``equation_or_param``: equation/algorithm ref, math expression, or concrete numeric parameter
  - ``verified_not_found``: explicit ``NOT_FOUND`` honesty tag with checked scope/reason

Shallow skimmed hand-waving (titles, bare URLs, arXiv/DOI name-drops, or
"inspired by X" buzzwords with zero primary-source receipt) is rejected
fail-closed.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.eval.self_perception import (
    SelfPerceptionSnapshot,
    compute_prior_art_receipt,
    snapshot_self_perception,
)
from fractalpus.eval.synergy_wave_injector import synthesize_synergies

SCHEMA_VERSION = "PriorArtGateReportV1"

VALID_RECEIPT_KINDS: frozenset[str] = frozenset(
    {
        "file_line",
        "commit_sha",
        "equation_or_param",
        "verified_not_found",
    }
)

# --- Prior-art section heading detection ---
_PRIOR_ART_HEADING_RE = re.compile(
    r"^(?P<hashes>#{1,6})\s+(?P<title>.+)$"
)
_PRIOR_ART_SECTION_KEYWORDS = (
    "prior art",
    "prior-art",
    "references",
    "citations",
    "literature",
    "related work",
    "papers",
    "external sources",
    "primary sources",
    "benchmarks",
)

# --- Citation trigger patterns ---
_ARXIV_RE = re.compile(
    r"(?:arXiv\s*:\s*\d{4}\.\d{4,5}(?:v\d+)?|https?://arxiv\.org/(?:abs|pdf|html)/\d{4}\.\d{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)
_DOI_RE = re.compile(
    r"(?:\bdoi\s*:\s*10\.\d{4,9}/[^\s\])>,;\"']+|https?://doi\.org/10\.\d{4,9}/[^\s\])>,;\"']+)",
    re.IGNORECASE,
)
_REPO_URL_RE = re.compile(
    r"https?://(?:github\.com|gitlab\.com|huggingface\.co)/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:/[^\s\])>,;\"']*)?",
    re.IGNORECASE,
)
_SKIM_PHRASE_RE = re.compile(
    r"\b(?:inspired\s+by|based\s+on|adapted\s+from|following\s+(?:the\s+)?|similar\s+to|"
    r"as\s+shown\s+in|as\s+proposed\s+(?:in|by)|from\s+the\s+paper|per\s+the\s+paper|"
    r"borrows?\s+from|prior\s+art|mechanisms?\s+from)\b",
    re.IGNORECASE,
)

# --- Primary-source receipt patterns ---
_FILE_LINE_RE = re.compile(
    r"(?<![A-Za-z0-9:/_.-])"
    r"(?P<path>(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,12}|"
    r"[A-Za-z0-9_.-]+\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java|kt|blood|md|json|toml|ya?ml|sql|sh|ps1))"
    r"(?::(?P<start>\d+)(?:-(?P<end>\d+))?|#L(?P<hstart>\d+)(?:-L?(?P<hend>\d+))?)"
    r"\b"
)
_COMMIT_SHA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:commit|sha|rev)\s*[:=#]?\s*`?(?P<sha>[0-9a-fA-F]{7,40})`?\b", re.IGNORECASE),
    re.compile(r"/(?:commit|blob|tree)/(?P<sha>[0-9a-fA-F]{7,40})\b", re.IGNORECASE),
    re.compile(r"@`?(?P<sha>[0-9a-fA-F]{7,40})`?\b"),
)
_EQUATION_OR_PARAM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:eq|equation|alg|algorithm|theorem|lemma|section|sec)\.?\s*\(?\d+(?:\.\d+)*\)?", re.IGNORECASE),
    re.compile(r"\$[^$\n]{2,120}(?:=|\\leq|\\geq|<|>|\\frac|\\sum|\\arg|\\min|\\max|\\alpha|\\beta|\\gamma|\\lambda|\\tau|\\epsilon|\\sigma|\\theta)[^$\n]{0,120}\$"),
    re.compile(
        r"\b(?:alpha|beta|gamma|delta|eps|epsilon|eta|lambda|tau|theta|sigma|lr|learning_rate|"
        r"temperature|top_p|top_k|k|n|m|p|q|threshold|margin|window|horizon|decay|beta1|beta2|"
        r"weight_decay|dropout|stride|batch_size|epochs?|steps?|rank|gamma_0)\s*"
        r"(?:=|<=|>=|<|>)\s*-?\d+(?:\.\d+)?(?:e[+-]?\d+)?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bO\([^)\n]{1,40}\)"),
)
_NOT_FOUND_TAG_RE = re.compile(
    r"(?:\[\s*NOT_FOUND\s*\]|`?NOT_FOUND`?)(?P<tail>[^\n.;]*)",
    re.IGNORECASE,
)

# Markdown list / table line helpers
_LIST_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)(?:[-*+]|\d+\.)\s+(?P<text>.+)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")

_PLAN_CONTRACT_CITATION_KEYS: tuple[str, ...] = (
    "prior_art",
    "prior_art_citations",
    "citations",
    "references",
    "sources",
)
_PLAN_CONTRACT_SCAN_KEYS: tuple[str, ...] = (
    "intent",
    "alternatives_rejected",
    "invariants",
)

JevDepthFn = Callable[["PriorArtCitation"], Mapping[str, Any] | bool]


@dataclass(frozen=True)
class CitationReceipt:
    """A concrete primary-source receipt extracted from a citation entry."""

    kind: str
    value: str
    path: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    path_verified: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "value": self.value,
        }
        if self.path is not None:
            payload["path"] = self.path
        if self.line_start is not None:
            payload["line_start"] = self.line_start
        if self.line_end is not None:
            payload["line_end"] = self.line_end
        if self.path_verified is not None:
            payload["path_verified"] = self.path_verified
        return payload


@dataclass(frozen=True)
class PriorArtCitation:
    """A single cited paper, repository, or prior-art claim with its receipts."""

    source_artifact: str
    line_no: int
    section: str
    raw_text: str
    identifiers: tuple[str, ...]
    receipts: tuple[CitationReceipt, ...]
    status: str  # "verified" | "verified_not_found" | "shallow_skim" | "dangling_receipt" | "jev_abstract_skim"
    violations: tuple[str, ...] = ()
    jev_depth: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"verified", "verified_not_found"} and not self.violations

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source_artifact": self.source_artifact,
            "line_no": self.line_no,
            "section": self.section,
            "raw_text": self.raw_text,
            "identifiers": list(self.identifiers),
            "receipts": [r.to_dict() for r in self.receipts],
            "status": self.status,
            "ok": self.ok,
            "violations": list(self.violations),
        }
        if self.jev_depth is not None:
            data["jev_depth"] = dict(self.jev_depth)
        return data


@dataclass(frozen=True)
class PriorArtGateReport:
    """Aggregate report returned by the anti-skim prior-art verification gate."""

    schema_version: str
    passed: bool
    citations: tuple[PriorArtCitation, ...]
    violations: tuple[str, ...]
    checked_artifacts: tuple[str, ...]
    jev_enabled: bool = False
    verify_paths: bool = False
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.passed

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.passed,
            "passed": self.passed,
            "checked_artifacts": list(self.checked_artifacts),
            "jev_enabled": self.jev_enabled,
            "verify_paths": self.verify_paths,
            "violations": list(self.violations),
            "summary": dict(self.summary),
            "citations": [c.to_dict() for c in self.citations],
        }


def _is_prior_art_heading(title: str) -> bool:
    low = re.sub(r"[*_`:]+", "", title).strip().lower()
    return any(kw in low for kw in _PRIOR_ART_SECTION_KEYWORDS)


def _extract_identifiers(text: str) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_ARXIV_RE, _DOI_RE, _REPO_URL_RE):
        for match in pattern.finditer(text):
            val = match.group(0).rstrip(".,;:")
            if val not in seen:
                seen.add(val)
                found.append(val)
    return tuple(found)


def _has_citation_trigger(text: str) -> bool:
    return bool(
        _ARXIV_RE.search(text)
        or _DOI_RE.search(text)
        or _REPO_URL_RE.search(text)
        or _SKIM_PHRASE_RE.search(text)
    )


def _extract_receipts(
    text: str,
    *,
    repo_root: Path | None = None,
    verify_paths: bool = False,
) -> tuple[list[CitationReceipt], list[str]]:
    receipts: list[CitationReceipt] = []
    violations: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    def _add(receipt: CitationReceipt) -> None:
        key = (receipt.kind, receipt.value)
        if key not in seen_pairs:
            seen_pairs.add(key)
            receipts.append(receipt)

    # 1. file:line receipts
    for match in _FILE_LINE_RE.finditer(text):
        raw_path = match.group("path")
        # Ignore scheme/domain fragments like "arxiv.org/abs/2301.12345" or "doi.org/..."
        start_idx = match.start()
        prefix = text[max(0, start_idx - 10) : start_idx].lower()
        if prefix.endswith("://"):
            continue
        start_s = match.group("start") or match.group("hstart")
        end_s = match.group("end") or match.group("hend")
        line_start = int(start_s) if start_s else None
        line_end = int(end_s) if end_s else line_start
        path_verified: bool | None = None

        if verify_paths and repo_root is not None:
            candidate = (repo_root / raw_path).resolve()
            try:
                candidate.relative_to(repo_root.resolve())
                in_repo = True
            except ValueError:
                in_repo = False
            if not in_repo or not candidate.is_file():
                path_verified = False
                violations.append(f"dangling_file_line:{raw_path}:{line_start}")
            else:
                try:
                    total_lines = len(candidate.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    total_lines = 0
                if line_start is None or line_start < 1 or (line_end is not None and line_end < line_start):
                    path_verified = False
                    violations.append(f"invalid_file_line_range:{raw_path}:{line_start}")
                elif line_end is not None and line_end > total_lines:
                    path_verified = False
                    violations.append(f"line_out_of_bounds:{raw_path}:{line_end}>{total_lines}")
                else:
                    path_verified = True

        _add(
            CitationReceipt(
                kind="file_line",
                value=match.group(0),
                path=raw_path,
                line_start=line_start,
                line_end=line_end,
                path_verified=path_verified,
            )
        )

    # 2. commit SHA receipts
    for pattern in _COMMIT_SHA_PATTERNS:
        for match in pattern.finditer(text):
            sha = match.group("sha").lower()
            _add(CitationReceipt(kind="commit_sha", value=sha))

    # 3. equation / algorithm / parameter receipts
    for pattern in _EQUATION_OR_PARAM_PATTERNS:
        for match in pattern.finditer(text):
            val = match.group(0).strip()
            _add(CitationReceipt(kind="equation_or_param", value=val))

    # 4. verified NOT_FOUND honesty tags
    for match in _NOT_FOUND_TAG_RE.finditer(text):
        tail = (match.group("tail") or "").strip(" :-—()[]`")
        if tail and len(tail.split()) >= 1:
            _add(CitationReceipt(kind="verified_not_found", value=f"NOT_FOUND: {tail}"))
        else:
            violations.append("bare_not_found_missing_scope")

    return receipts, violations


def _build_citation(
    *,
    source_artifact: str,
    line_no: int,
    section: str,
    raw_text: str,
    repo_root: Path | None = None,
    verify_paths: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> PriorArtCitation:
    clean_text = " ".join(raw_text.strip().split())
    identifiers = _extract_identifiers(clean_text)
    receipts, receipt_violations = _extract_receipts(
        clean_text,
        repo_root=repo_root,
        verify_paths=verify_paths,
    )
    violations: list[str] = list(receipt_violations)
    jev_depth: dict[str, Any] | None = None

    has_primary = any(r.kind in {"file_line", "commit_sha", "equation_or_param"} for r in receipts)
    has_not_found = any(r.kind == "verified_not_found" for r in receipts)
    has_dangling = any(
        v.startswith(("dangling_file_line:", "invalid_file_line_range:", "line_out_of_bounds:"))
        for v in violations
    )

    if has_dangling:
        status = "dangling_receipt"
    elif has_primary:
        status = "verified"
    elif has_not_found:
        status = "verified_not_found"
    else:
        status = "shallow_skim"
        violations.append("missing_primary_source_receipt")

    # Optional S1 Jev depth check (only when opted in / injected)
    if jev_fn is not None and status == "verified":
        probe = PriorArtCitation(
            source_artifact=source_artifact,
            line_no=line_no,
            section=section,
            raw_text=clean_text,
            identifiers=identifiers,
            receipts=tuple(receipts),
            status=status,
            violations=tuple(violations),
        )
        try:
            verdict = jev_fn(probe)
        except Exception as exc:  # noqa: BLE001
            status = "jev_abstract_skim"
            violations.append(f"jev_check_error:{type(exc).__name__}")
            jev_depth = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            if isinstance(verdict, bool):
                is_skim = not verdict
                jev_depth = {"ok": verdict, "shallow_skim": is_skim}
            elif isinstance(verdict, Mapping):
                if "shallow_skim" in verdict:
                    is_skim = bool(verdict["shallow_skim"])
                elif "ok" in verdict:
                    is_skim = not bool(verdict["ok"])
                elif "passed" in verdict:
                    is_skim = not bool(verdict["passed"])
                else:
                    # Ambiguous/invalid response fails closed.
                    is_skim = True
                jev_depth = dict(verdict)
            else:
                is_skim = True
                jev_depth = {"ok": False, "error": "invalid_jev_verdict_type"}
            if is_skim:
                status = "jev_abstract_skim"
                violations.append("jev_abstract_skim")

    return PriorArtCitation(
        source_artifact=source_artifact,
        line_no=line_no,
        section=section,
        raw_text=clean_text,
        identifiers=identifiers,
        receipts=tuple(receipts),
        status=status,
        violations=tuple(dict.fromkeys(violations)),
        jev_depth=jev_depth,
    )


def _extract_markdown_units(text: str) -> list[tuple[int, str, str]]:
    """Return ``(line_no, section_title, unit_text)`` candidates from Markdown."""
    lines = text.splitlines()
    units: list[tuple[int, str, str]] = []
    current_section = "<document>"
    current_level = 0
    in_prior_art = False
    in_code_fence = False

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Skip fenced code blocks
        if stripped.startswith(("```", "~~~")):
            in_code_fence = not in_code_fence
            i += 1
            continue
        if in_code_fence:
            i += 1
            continue

        heading_m = _PRIOR_ART_HEADING_RE.match(stripped)
        if heading_m:
            level = len(heading_m.group("hashes"))
            title = heading_m.group("title").strip()
            if _is_prior_art_heading(title):
                current_section = title
                current_level = level
                in_prior_art = True
            else:
                if in_prior_art and level <= current_level:
                    in_prior_art = False
                current_section = title
                current_level = level
            i += 1
            continue

        if not stripped:
            i += 1
            continue

        # Markdown table rows
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 3:
            if _TABLE_SEP_RE.match(stripped):
                i += 1
                continue
            # Skip obvious header rows inside tables when followed by separator line
            if i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1].strip()):
                i += 1
                continue
            if in_prior_art or _has_citation_trigger(stripped):
                units.append((i + 1, current_section, stripped))
            i += 1
            continue

        # List items (group indented continuation lines into the same unit)
        list_m = _LIST_ITEM_RE.match(line)
        if list_m:
            base_indent = len(list_m.group("indent").expandtabs(4))
            buf = [list_m.group("text").strip()]
            start_line = i + 1
            i += 1
            while i < n:
                nxt = lines[i]
                nxt_stripped = nxt.strip()
                if not nxt_stripped:
                    break
                if _PRIOR_ART_HEADING_RE.match(nxt_stripped):
                    break
                nxt_indent = len(nxt[: len(nxt) - len(nxt.lstrip(" \t"))].expandtabs(4))
                nxt_list = _LIST_ITEM_RE.match(nxt)
                if nxt_list and nxt_indent <= base_indent:
                    break
                buf.append(nxt_stripped)
                i += 1
            combined = " ".join(buf)
            if in_prior_art or _has_citation_trigger(combined):
                units.append((start_line, current_section, combined))
            continue

        # Prose paragraph
        start_line = i + 1
        buf = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if not nxt or _PRIOR_ART_HEADING_RE.match(nxt) or _LIST_ITEM_RE.match(lines[i]):
                break
            if nxt.startswith("|") and nxt.endswith("|"):
                break
            buf.append(nxt)
            i += 1
        combined = " ".join(buf)
        if _has_citation_trigger(combined):
            units.append((start_line, current_section, combined))

    return units


def _resolve_default_s1_model() -> str:
    """Resolve the configured System-1 model slug via ``fractalpus.config_loader``."""
    try:
        from fractalpus.config_loader import load_config

        cfg = load_config()
        models = cfg.get("models") if isinstance(cfg, Mapping) else {}
        if isinstance(models, Mapping):
            for key in ("system1", "s1", "jev", "jev_model"):
                val = models.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    except Exception:
        pass
    from fractalpus.jev_cells.craft_advisor import JEV_1_16_MODEL

    return JEV_1_16_MODEL


def _make_default_jev_depth_fn() -> JevDepthFn:
    """Build a lazy System-1 Jev depth-check adapter with no hardcoded model slugs."""

    def _check(citation: PriorArtCitation) -> dict[str, Any]:
        from fractalpus.jev_cells import ask_pack

        model_slug = _resolve_default_s1_model()
        state = {
            "section": citation.section,
            "citation_text": citation.raw_text,
            "identifiers": list(citation.identifiers),
            "receipts": [r.to_dict() for r in citation.receipts],
        }
        questions = [
            {
                "id": "primary_source_depth",
                "type": "noul",
                "instructions": (
                    "Does `state.citation_text` extract a concrete primary-source mechanism "
                    "(file:line, commit SHA, equation/parameter, or verified NOT_FOUND scope) "
                    "rather than a shallow title/abstract name-drop?"
                ),
                "criteria": {
                    "true": "Yes, it provides verifiable primary-source mechanism receipts.",
                    "false": "No, it is an abstract-only skim, buzzword, or bare citation.",
                },
            }
        ]
        decision = ask_pack(
            state,
            questions,
            model=model_slug,
            timeout_s=15.0,
            emit_receipt=False,
            require_receipt_ledger=False,
            enforce_budget=False,
            capture_provenance="repo_static_asset",
        )
        if decision.status != "ok":
            return {
                "ok": False,
                "shallow_skim": True,
                "model": model_slug,
                "status": decision.status,
                "error_code": decision.error_code,
            }
        ans = decision.answer.get("answers", {}) if isinstance(decision.answer, Mapping) else {}
        entry = ans.get("primary_source_depth")
        prob: float | None = None
        if isinstance(entry, (int, float)) and not isinstance(entry, bool):
            prob = float(entry)
        elif isinstance(entry, Mapping):
            for key in ("noul", "probability", "prob", "value", "score"):
                v = entry.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    prob = float(v)
                    break
        if prob is not None and (not math.isfinite(prob) or prob < 0.0 or prob > 1.0):
            return {
                "ok": False,
                "shallow_skim": True,
                "model": decision.answered_model or model_slug,
                "probability": None,
                "response_sha256": decision.response_sha256,
            }
        is_deep = prob is not None and math.isfinite(prob) and 0.5 <= prob <= 1.0
        return {
            "ok": is_deep,
            "shallow_skim": not is_deep,
            "model": decision.answered_model or model_slug,
            "probability": prob,
            "response_sha256": decision.response_sha256,
        }

    return _check


def extract_prior_art_citations(
    text: str,
    *,
    source_artifact: str = "<memory>",
    repo_root: Path | str | None = None,
    verify_paths: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> list[PriorArtCitation]:
    """Extract and evaluate all prior-art citations from Markdown text."""
    root = Path(repo_root).resolve() if repo_root is not None else None
    units = _extract_markdown_units(text)
    return [
        _build_citation(
            source_artifact=source_artifact,
            line_no=line_no,
            section=section,
            raw_text=unit_text,
            repo_root=root,
            verify_paths=verify_paths,
            jev_fn=jev_fn,
        )
        for line_no, section, unit_text in units
    ]


def _summarize_citations(citations: Sequence[PriorArtCitation]) -> dict[str, Any]:
    counts: dict[str, int] = {
        "total": len(citations),
        "verified": 0,
        "verified_not_found": 0,
        "shallow_skim": 0,
        "dangling_receipt": 0,
        "jev_abstract_skim": 0,
    }
    for c in citations:
        counts[c.status] = counts.get(c.status, 0) + 1
    return counts


def _finalize_report(
    *,
    citations: Sequence[PriorArtCitation],
    checked_artifacts: Sequence[str],
    extra_violations: Sequence[str] = (),
    require_citations: bool = False,
    jev_enabled: bool = False,
    verify_paths: bool = False,
) -> PriorArtGateReport:
    violations: list[str] = list(extra_violations)
    if require_citations and not citations:
        violations.append("no_prior_art_citations_found")
    for c in citations:
        if not c.ok:
            for v in c.violations:
                violations.append(f"{c.source_artifact}:{c.line_no}:{v}")
    passed = len(violations) == 0 and all(c.ok for c in citations)
    return PriorArtGateReport(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        citations=tuple(citations),
        violations=tuple(dict.fromkeys(violations)),
        checked_artifacts=tuple(checked_artifacts),
        jev_enabled=jev_enabled,
        verify_paths=verify_paths,
        summary=_summarize_citations(citations),
    )


def verify_prior_art_text(
    text: str,
    *,
    source_artifact: str = "<memory>",
    repo_root: Path | str | None = None,
    verify_paths: bool = False,
    require_citations: bool = False,
    use_jev: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> PriorArtGateReport:
    """Verify Markdown prior-art citations against primary-source receipt rules."""
    effective_jev = jev_fn if jev_fn is not None else (_make_default_jev_depth_fn() if use_jev else None)
    citations = extract_prior_art_citations(
        text,
        source_artifact=source_artifact,
        repo_root=repo_root,
        verify_paths=verify_paths,
        jev_fn=effective_jev,
    )
    return _finalize_report(
        citations=citations,
        checked_artifacts=(source_artifact,),
        require_citations=require_citations,
        jev_enabled=effective_jev is not None,
        verify_paths=verify_paths,
    )


def _format_contract_entry(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, Mapping):
        parts: list[str] = []
        for k in (
            "source",
            "title",
            "url",
            "id",
            "claim",
            "mechanism",
            "receipt",
            "file_line",
            "commit_sha",
            "equation",
            "parameter",
            "status",
            "reason",
            "note",
            "description",
        ):
            val = entry.get(k)
            if val is not None and str(val).strip():
                if k == "commit_sha":
                    parts.append(f"commit {val}")
                elif k == "status" and str(val).strip().upper() == "NOT_FOUND":
                    parts.append("NOT_FOUND")
                else:
                    parts.append(str(val).strip())
        if not parts:
            return json.dumps(entry, sort_keys=True)
        return " | ".join(parts)
    return str(entry)


def verify_plan_contract_prior_art(
    contract: Mapping[str, Any],
    *,
    source_artifact: str = "<PlanContractV1>",
    repo_root: Path | str | None = None,
    verify_paths: bool = False,
    require_citations: bool = False,
    use_jev: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> PriorArtGateReport:
    """Verify prior-art citations inside a ``PlanContractV1`` mapping."""
    if not isinstance(contract, Mapping):
        return _finalize_report(
            citations=(),
            checked_artifacts=(source_artifact,),
            extra_violations=(f"contract_not_mapping:{source_artifact}",),
            require_citations=require_citations,
            jev_enabled=bool(use_jev or jev_fn is not None),
            verify_paths=verify_paths,
        )
    root = Path(repo_root).resolve() if repo_root is not None else None
    effective_jev = jev_fn if jev_fn is not None else (_make_default_jev_depth_fn() if use_jev else None)
    citations: list[PriorArtCitation] = []
    extra_violations: list[str] = []

    # Explicit citation fields: every entry is evaluated.
    for key in _PLAN_CONTRACT_CITATION_KEYS:
        raw_val = contract.get(key)
        if not raw_val:
            continue
        entries = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
        for idx, entry in enumerate(entries, start=1):
            text = _format_contract_entry(entry)
            if not text.strip():
                extra_violations.append(f"empty_citation_entry:{key}:{idx}")
                continue
            citations.append(
                _build_citation(
                    source_artifact=source_artifact,
                    line_no=idx,
                    section=key,
                    raw_text=text,
                    repo_root=root,
                    verify_paths=verify_paths,
                    jev_fn=effective_jev,
                )
            )

    # Free-text contract fields: only evaluate items that trigger prior-art patterns.
    for key in _PLAN_CONTRACT_SCAN_KEYS:
        raw_val = contract.get(key)
        if not raw_val:
            continue
        entries = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
        for idx, entry in enumerate(entries, start=1):
            text = _format_contract_entry(entry)
            if text.strip() and _has_citation_trigger(text):
                citations.append(
                    _build_citation(
                        source_artifact=source_artifact,
                        line_no=idx,
                        section=key,
                        raw_text=text,
                        repo_root=root,
                        verify_paths=verify_paths,
                        jev_fn=effective_jev,
                    )
                )

    return _finalize_report(
        citations=citations,
        checked_artifacts=(source_artifact,),
        extra_violations=extra_violations,
        require_citations=require_citations,
        jev_enabled=effective_jev is not None,
        verify_paths=verify_paths,
    )


def verify_prior_art_artifact(
    path: Path | str,
    *,
    repo_root: Path | str | None = None,
    verify_paths: bool = False,
    require_citations: bool = False,
    use_jev: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> PriorArtGateReport:
    """Verify a Markdown artifact (``research.md``/``plan.md``) or ``PlanContractV1`` JSON file."""
    target = Path(path)
    label = target.as_posix()
    if not target.is_file():
        return _finalize_report(
            citations=(),
            checked_artifacts=(label,),
            extra_violations=(f"artifact_missing:{label}",),
            jev_enabled=bool(use_jev or jev_fn is not None),
            verify_paths=verify_paths,
        )

    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _finalize_report(
            citations=(),
            checked_artifacts=(label,),
            extra_violations=(f"artifact_unreadable:{label}:{type(exc).__name__}",),
            jev_enabled=bool(use_jev or jev_fn is not None),
            verify_paths=verify_paths,
        )

    if target.suffix.lower() == ".json":
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            return _finalize_report(
                citations=(),
                checked_artifacts=(label,),
                extra_violations=(f"invalid_json:{label}:{exc.msg}",),
                jev_enabled=bool(use_jev or jev_fn is not None),
                verify_paths=verify_paths,
            )
        if not isinstance(payload, Mapping):
            return _finalize_report(
                citations=(),
                checked_artifacts=(label,),
                extra_violations=(f"json_not_object:{label}",),
                jev_enabled=bool(use_jev or jev_fn is not None),
                verify_paths=verify_paths,
            )
        return verify_plan_contract_prior_art(
            payload,
            source_artifact=label,
            repo_root=repo_root,
            verify_paths=verify_paths,
            require_citations=require_citations,
            use_jev=use_jev,
            jev_fn=jev_fn,
        )

    return verify_prior_art_text(
        raw,
        source_artifact=label,
        repo_root=repo_root,
        verify_paths=verify_paths,
        require_citations=require_citations,
        use_jev=use_jev,
        jev_fn=jev_fn,
    )


def verify_prior_art_artifacts(
    paths: Sequence[Path | str],
    *,
    repo_root: Path | str | None = None,
    verify_paths: bool = False,
    require_citations: bool = False,
    use_jev: bool = False,
    jev_fn: JevDepthFn | None = None,
) -> PriorArtGateReport:
    """Verify multiple research/plan artifacts and merge their reports."""
    all_citations: list[PriorArtCitation] = []
    all_violations: list[str] = []
    checked: list[str] = []
    overlap_docs: list[str] = []
    for p in paths:
        sub = verify_prior_art_artifact(
            p,
            repo_root=repo_root,
            verify_paths=verify_paths,
            require_citations=False,
            use_jev=use_jev,
            jev_fn=jev_fn,
        )
        all_citations.extend(sub.citations)
        all_violations.extend(sub.violations)
        checked.extend(sub.checked_artifacts)
        target = Path(p)
        if target.is_file():
            try:
                overlap_docs.append(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                pass
    overlap_receipt = compute_prior_art_receipt(overlap_docs)
    report = _finalize_report(
        citations=all_citations,
        checked_artifacts=checked,
        extra_violations=all_violations,
        require_citations=require_citations,
        jev_enabled=bool(use_jev or jev_fn is not None),
        verify_paths=verify_paths,
    )
    report.summary["prior_art_overlap"] = overlap_receipt.to_dict()
    return report


def collect_prior_art_self_perception(
    root: Path | str,
    *,
    prior_art_docs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Snapshot collective organ self-perception with prior-art overlap receipts."""
    snapshot = snapshot_self_perception(root, prior_art_docs=prior_art_docs)
    return snapshot.to_dict()


def suggest_prior_art_synergies(
    source: SelfPerceptionSnapshot | Path | str,
    *,
    min_leverage: float = 0.70,
) -> list[dict[str, Any]]:
    """Synthesize serialized cross-organ synergy proposals for prior-art waves."""
    if (
        isinstance(min_leverage, bool)
        or not isinstance(min_leverage, (int, float))
        or not math.isfinite(min_leverage)
        or min_leverage < 0.0
        or min_leverage > 1.0
    ):
        raise ValueError(f"min_leverage must be a finite float in [0.0, 1.0], got {min_leverage!r}")
    snapshot = (
        snapshot_self_perception(source)
        if isinstance(source, (str, Path))
        else source
    )
    proposals = synthesize_synergies(snapshot, min_leverage=min_leverage)
    return [p.to_dict() for p in proposals]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.eval.prior_art_gate",
        description="Anti-Skim Primary-Source Prior-Art Mechanism Verification Gate.",
    )
    parser.add_argument("paths", nargs="+", help="Markdown or PlanContractV1 JSON files to verify.")
    parser.add_argument("--repo-root", default=".", help="Repository root for --verify-paths checks.")
    parser.add_argument(
        "--verify-paths",
        action="store_true",
        help="Verify that cited repo-relative file:line receipts exist and are in bounds.",
    )
    parser.add_argument(
        "--require-citations",
        action="store_true",
        help="Fail if zero prior-art citations are found across the checked artifacts.",
    )
    parser.add_argument(
        "--use-jev",
        action="store_true",
        help="Run optional System-1 Jev depth check (model slug resolved via config_loader).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = verify_prior_art_artifacts(
        args.paths,
        repo_root=args.repo_root,
        verify_paths=bool(args.verify_paths),
        require_citations=bool(args.require_citations),
        use_jev=bool(args.use_jev),
    )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(
            f"prior_art_gate: passed={report.passed} "
            f"total={report.summary.get('total', 0)} "
            f"verified={report.summary.get('verified', 0)} "
            f"not_found={report.summary.get('verified_not_found', 0)} "
            f"shallow_skim={report.summary.get('shallow_skim', 0)} "
            f"violations={len(report.violations)}"
        )
        for v in report.violations:
            print(f"  - {v}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
