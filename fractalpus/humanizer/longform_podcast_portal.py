"""Multi-stage long-form technical podcast producer with zero-slop gating.

Composes a 6-stage pipeline using pure Python stdlib plus sibling Fractalpus
humanizer and podcast modules:

1. Repo Investigation (``anchor_factual_claims`` + ``run_readonly_investigation``)
2. Showrunner Multi-Chapter Outline (``plan_episode`` + rolling metaphor retirement)
3. Chapter Dialogue Generation (OpenRouter DeepSeek Flash or zero-slop deterministic S0)
4. Automatic S0 ``ProseSlopAuditor`` + Targeted Repair Loop (fail-closed)
5. Hosted Jev 1.16.0 S1 Listenability Check (fail-open, honest receipt)
6. Artifact Writing, Conditional Render, and Fail-Closed Receipt
"""

# ruff: noqa: BLE001
from __future__ import annotations

import hashlib
import inspect
import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.humanizer.anti_slop_prose_gate import (
    ProseSlopAuditor,
    _extract_source_anchors,
    audit_prose_slop,
    audit_source_grounding,
    repair_slop_deterministic,
    resolve_jev_model_slug,
)
from fractalpus.humanizer.dyadic_showrunner import (
    compile_host_personas,
    enforce_dyadic_act_closure,
)
from fractalpus.humanizer.investigative_engine import (
    OPENROUTER_CHAT_URL,
    OPENROUTER_MODEL,
    _http_openrouter_call,
    _resolve_openrouter_key,
    anchor_factual_claims,
    run_readonly_investigation,
    scrub_egress_text,
)
from fractalpus.podcast.pipeline import plan_episode, render_episode
from fractalpus.quality.deliverable_qa_gate import (
    validate_deliverable_qa_receipt,
    verify_deliverable_qa,
    write_deliverable_qa_receipt,
)

__all__ = ["build_recent_changes_dossier", "produce_longform_podcast"]

_DEFAULT_HOSTS: tuple[str, ...] = ("Maya", "Leo", "Nova", "Kai")
_DEFAULT_VOICES: tuple[str, ...] = ("af_heart", "am_michael", "af_bella", "am_fenrir")
_BASE_MIN_ANCHOR_RECALL = 0.50
_MIN_SCALED_ANCHOR_RECALL = 0.15
_FULL_LENGTH_GROUNDING_MINUTES = 15.0
_SPOKEN_WORDS_PER_ANCHOR = 20.0
_MAX_CONTINUATIONS = 3
_MAX_REPAIR_PASSES = 3

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_BACKTICK_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'`]+")
_UNIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^\s\"'`]+")
_FILE_PATH_RE = re.compile(
    r"\b[\w./\\-]+\.(?:py|rs|ts|tsx|js|jsx|json|toml|yaml|yml|md|sh|ps1|txt|wav|mp3)\b",
    re.IGNORECASE,
)
_HEX_SHA_RE = re.compile(r"\b(?=[0-9a-f]{7,40}\b)[0-9a-f]*\d[0-9a-f]*\b", re.IGNORECASE)
_HEX_WORD_RE = re.compile(r"\b(?:deadbeef|cafebabe|feedface|badc0de)\b", re.IGNORECASE)
_PR_ISSUE_REF_RE = re.compile(r"\b(?:PR|pull\s+request|issue|ticket)\s*#?\d{2,6}\b", re.IGNORECASE)
_CLI_FLAG_RE = re.compile(r"(?<!\w)--[a-z][a-z0-9-]{1,}\b")
_ENV_VAR_RE = re.compile(
    r"(?:\$PATH\b|%PATH%|\b(?:PYTHONPATH|LD_LIBRARY_PATH|DYLD_LIBRARY_PATH|CONDA_PREFIX|VIRTUAL_ENV)\b"
    r"|\b(?:on|in)\s+PATH\b|\bPATH\s+(?:variable|env(?:ironment)?)\b)"
)
_PKG_MANAGER_PATH_RE = re.compile(
    r"(?:/opt/homebrew(?:/[^\s\"'`]+)*|/usr/local/bin(?:/[^\s\"'`]+)*"
    r"|\bsite-packages\b|\bnode_modules\b|\b(?:miniforge3|miniconda3)/envs(?:/[^\s\"'`]+)*)"
)
_SPEAKER_LINE_RE = re.compile(r"^\*\*([^:*]+):\*\*\s*(.+)$")
_METAPHOR_FAMILY_DETAIL_RE = re.compile(r"Metaphor family '([^']+)' reused", re.IGNORECASE)
_MULTISPACE_RE = re.compile(r"[ \t]+")

_CHAPTER_BLUEPRINTS: tuple[tuple[str, str, str], ...] = (
    (
        "Why This Problem Refuses to Stay Quiet",
        "frame the operational pain point, failure signals, and why simple patches stopped holding",
        "Which failure mode breaks first when real workloads diverge from assumptions?",
    ),
    (
        "Tracing the Real Data Path",
        "walk through how state enters the system, transforms across boundaries, and hits storage",
        "Where does hidden latency accumulate between the request boundary and durable confirmation?",
    ),
    (
        "Where Old Shortcuts Crack Under Load",
        "examine legacy trade-offs, brittle assumptions, and concrete numbers behind regressions",
        "Which metric moved first once real inputs replaced synthetic happy-path checks?",
    ),
    (
        "Drawing Harder Boundaries and Contracts",
        "debate strict schemas, explicit ownership, and how interfaces prevent accidental coupling",
        "How do you keep contracts tight without burying developers under ceremony?",
    ),
    (
        "Verification That Cannot Lie to Us",
        "contrast surface-level smoke checks with fail-closed gates tied to real artifacts",
        "What stops a green status badge from masking a silent behavioral drop?",
    ),
    (
        "Keeping Concurrency Honest and Bounded",
        "unpack coordination costs, contention hotspots, and deterministic ordering guarantees",
        "When parallel tasks finish out of order, what guarantees final state stays consistent?",
    ),
    (
        "Recovering Cleanly When Dependencies Fail",
        "explore timeout budgets, fallback paths, and honest degradation when external services stall",
        "If an upstream provider drops mid-run, which invariant must stay intact?",
    ),
    (
        "Operating It Without Heroics",
        "review observability receipts, rollback speed, and what on-call engineers actually read",
        "When an alert fires during an incident, which single number points straight at the cause?",
    ),
    (
        "What We Would Cut or Rebuild Next",
        "weigh remaining technical debt, candid open risks, and next measurable milestones",
        "If we had to trim half the complexity next, which piece survives and why?",
    ),
)

_DETERMINISTIC_HOST_A_ANGLES: tuple[str, ...] = (
    "Focusing on {topic}: when {beat}, teams often discover that silent defaults hide regressions until real runs expose them.",
    "One recurring tension around {topic} is how {beat} behaves under load, where tail latency and retry churn show up before error counters climb.",
    "Skipping explicit receipts around {topic} makes post-incident review guesswork. Engineers need direct measurements tied to actual runs.",
    "Think about long-term maintenance cost. Whenever {beat} depends on unwritten conventions, new contributors can break invariants unintentionally.",
    "Tighter boundaries around {topic} reduce edge-case surprises because explicit preconditions surface invalid assumptions early.",
    "That brings us to the central question here: {question} Answering that with direct traces usually clarifies the design faster than another planning meeting.",
    "Partial success can quietly corrupt downstream state. Recording clear pass or fail status at every handoff keeps recovery straightforward.",
    "Notice how {claim_phrase} anchors this discussion. Without concrete baselines like that, optimization debates drift into pure opinion.",
    "Speed matters, yet predictable failure behavior matters more during high-pressure releases. Clean rollback beats clever tuning when inputs behave unexpectedly.",
    "When auditing a system built around {topic}, the key check is whether an engineer can inspect the raw output artifact directly without trusting summary prose.",
)

_DETERMINISTIC_HOST_B_ANGLES: tuple[str, ...] = (
    "That holds up in principle, though adding friction where teams iterate quickly carries a real cost. If {beat} requires too many manual checks, people eventually bypass them.",
    "Fair point on {topic}, and the real tension sits between strictness and throughput. Checks should catch broken invariants while leaving unrelated work alone.",
    "Looking closely at {question}, repeated serialization and coordination overhead often matter as much as raw compute when throughput scales.",
    "Any claim that a change is self-healing deserves skepticism until rollback behavior under partial outages is demonstrated in a real recovery log.",
    "One practical way to handle {topic} is isolating pure decision logic from network side effects so engineers can reproduce failures locally in seconds.",
    "Keep an eye on {claim_phrase} as volume climbs. Early wins can look clear in isolation while memory pressure and lock wait time tell a different story later.",
    "Good engineering prose and good telemetry share the same rule: state what actually ran, state what skipped, and leave zero room for wishful thinking.",
    "Teams sometimes over-engineer speculative scaling paths while ignoring malformed inputs right at the front door. Validation at entry pays off faster.",
    "Every extra abstraction layer charges a debugging tax during incident triage. Direct, readable flow wins whenever performance stays within budget.",
    "Before moving past {beat}, worth flagging one open risk: assumptions baked into today's schema deserve an explicit expiry date and owner.",
)


_DETERMINISTIC_HOST_C_ANGLES: tuple[str, ...] = (
    "From an operations standpoint on {topic}, the decisive question is what happens when {beat} degrades mid-run at peak load.",
    "During an incident touching {topic}, teams want one unambiguous receipt tied to {claim_phrase} rather than three dashboards that disagree.",
    "Recovery speed around {topic} depends on whether rollback leaves {beat} clean without manual database surgery.",
    "Look at the operational blast radius of {question} Isolating state transitions keeps partial failures contained to a single lane.",
    "When {beat} runs unattended overnight, deterministic retry rules matter far more than optimistic peak throughput benchmarks.",
    "Alert noise hides real regressions in {topic}. Tying pages strictly to violated invariants around {claim_phrase} keeps on-call sharp.",
    "Stale caches and orphaned locks are where {topic} usually breaks in production, not in clean single-threaded tests.",
    "Before trusting automation around {beat}, verify what the shutdown path leaves behind when a worker exits mid-step.",
    "Predictable latency budgets give operators room to act. Hidden background retries inside {topic} erase that margin quickly.",
    "Every manual runbook step attached to {beat} is a future outage waiting for the busiest hour of the week.",
)

_DETERMINISTIC_HOST_D_ANGLES: tuple[str, ...] = (
    "Zooming out to developer experience on {topic}, {beat} only sticks if the fast path matches the safe path by default.",
    "Users rarely care about internal abstractions behind {topic}. They notice whether {question} resolves cleanly on the first try.",
    "When {claim_phrase} drives a product workflow, clear error messages save more engineering hours than clever micro-optimizations.",
    "Adoption breaks down when {beat} forces contributors to memorize tribal lore. Self-describing schemas keep onboarding fast.",
    "Stepping back from implementation details, the biggest win in {topic} is removing steps developers used to run by hand.",
    "If we ask teams to adopt tighter gates on {topic}, the feedback loop around {beat} has to stay quick enough for daily iteration.",
    "Readable outputs build trust faster than dense logs. Showing {claim_phrase} right next to the decision makes reviews effortless.",
    "Complexity that never reaches the user still slows shipping. Trimming unnecessary knobs around {topic} helps everyone move faster.",
    "A strong contract for {beat} lets downstream builders experiment safely without waiting on central approval queues.",
    "Closing the loop on {question}, the simplest design that preserves exact receipts usually wins both reliability and adoption.",
)

_PANEL_ROLE_SPECS: tuple[tuple[str, str], ...] = (
    ("Lead Architect", "frames system structure, invariants, and exact boundaries"),
    ("Skeptical Reviewer", "challenges assumptions, edge cases, and failure modes"),
    ("Operations Pragmatist", "focuses on reliability, incident triage, rollback, and receipts"),
    ("Product and DX Strategist", "weighs developer experience, adoption, and user-facing clarity"),
)


def _normalize_host_list(
    hosts: Sequence[str],
    *,
    host_count: int | None = None,
) -> list[str]:
    """Normalize, deduplicate, and optionally size-pad/truncate a host list for 1..N hosts."""
    cleaned: list[str] = []
    for h in hosts:
        name = re.sub(r"[^A-Za-z0-9 _-]", "", str(h or "")).strip()
        if name and name not in cleaned:
            cleaned.append(name)

    if host_count is None:
        return cleaned if cleaned else list(_DEFAULT_HOSTS[:2])

    target = max(1, int(host_count))
    if len(cleaned) > target:
        return cleaned[:target]

    result = list(cleaned)
    for default_name in _DEFAULT_HOSTS:
        if len(result) >= target:
            break
        if default_name not in result:
            result.append(default_name)

    idx = len(_DEFAULT_HOSTS) + 1
    while len(result) < target:
        candidate = f"Host{idx}"
        if candidate not in result:
            result.append(candidate)
        idx += 1
    return result


def _normalize_voices_for_hosts(voices: Sequence[str], host_count: int) -> list[str]:
    """Normalize voice list for ``host_count`` hosts.

    - For 1-host solo memos: only 1 voice is required.
    - When caller passes the default 2-tuple (or 2 distinct voices) for a 3+/N-host show,
      expand cleanly from ``_DEFAULT_VOICES`` (cycling beyond 4) so multi-host episodes
      receive distinct voices automatically.
    - When caller explicitly passes duplicate voices for a multi-host show (e.g. two
      identical voices for a 2-host episode), preserve them so fail-closed prechecks fire.
    """
    cleaned = [str(v).strip() for v in voices if str(v).strip()]
    target = max(1, int(host_count))
    if not cleaned:
        cleaned = list(_DEFAULT_VOICES[: max(1, min(target, len(_DEFAULT_VOICES)))])

    if target == 1:
        return [cleaned[0]]

    distinct_cleaned = list(dict.fromkeys(cleaned))
    # Preserve intentional duplicate-voice collapse (e.g. ("af_heart", "af_heart") for 2-host)
    if len(cleaned) >= 2 and len(distinct_cleaned) < len(cleaned) and len(distinct_cleaned) < target:
        return cleaned

    if len(cleaned) >= target:
        return cleaned[:target]

    # Expand from default voice pool when fewer voices than hosts were provided
    expanded = list(cleaned)
    for dv in _DEFAULT_VOICES:
        if len(expanded) >= target:
            break
        if dv not in expanded:
            expanded.append(dv)
    cycle_idx = 0
    while len(expanded) < target:
        expanded.append(_DEFAULT_VOICES[cycle_idx % len(_DEFAULT_VOICES)])
        cycle_idx += 1
    return expanded


def _normalize_hosts(hosts: Sequence[str]) -> tuple[str, str]:
    pair = _normalize_host_list(hosts, host_count=2)
    return pair[0], pair[1]


def _sanitize_for_speech(text: str) -> str:
    """Remove raw URLs, code blocks, backticks, file paths, and hex SHAs for spoken audio."""
    cleaned = scrub_egress_text(str(text or ""))
    cleaned = _BACKTICK_FENCE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _WIN_PATH_RE.sub("", cleaned)
    cleaned = _UNIX_USER_PATH_RE.sub("", cleaned)
    cleaned = _FILE_PATH_RE.sub("", cleaned)
    cleaned = _HEX_SHA_RE.sub("", cleaned)
    cleaned = _HEX_WORD_RE.sub("", cleaned)
    cleaned = _PR_ISSUE_REF_RE.sub("", cleaned)
    cleaned = _CLI_FLAG_RE.sub("", cleaned)
    cleaned = _ENV_VAR_RE.sub("the environment", cleaned)
    cleaned = _PKG_MANAGER_PATH_RE.sub("the local environment", cleaned)
    cleaned = cleaned.replace("`", "").replace("*", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _count_words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def _extract_llm_content(resp: Any) -> str:
    if not isinstance(resp, Mapping):
        return ""
    choices = resp.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, Mapping):
        return ""
    msg = first.get("message")
    if not isinstance(msg, Mapping):
        return ""
    content = msg.get("content")
    return content.strip() if isinstance(content, str) else ""


def _make_llm_caller(
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None,
    deterministic: bool,
) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    if deterministic:
        return None
    if client_fn is not None:
        return client_fn
    if _resolve_openrouter_key():
        return lambda payload: _http_openrouter_call(payload, api_url=OPENROUTER_CHAT_URL)
    return None


_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_MD_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _scrub_source_briefing(source_text: str) -> str:
    """Scrub secrets, URLs, and local user paths from source_text while keeping facts & currency."""
    raw = str(source_text or "").strip()
    if not raw:
        return ""
    cleaned_lines: list[str] = []
    for line in raw.splitlines():
        scrubbed = scrub_egress_text(line)
        scrubbed = _URL_RE.sub("", scrubbed)
        scrubbed = _WIN_PATH_RE.sub("", scrubbed)
        scrubbed = _UNIX_USER_PATH_RE.sub("", scrubbed)
        scrubbed = _MULTISPACE_RE.sub(" ", scrubbed).rstrip()
        cleaned_lines.append(scrubbed)
    return "\n".join(cleaned_lines).strip()


def _extract_source_points(raw_section: str) -> list[str]:
    points: list[str] = []
    in_fence = False
    for raw_line in (raw_section or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        if _MD_HEADING_RE.match(stripped):
            heading_text = _MD_HEADING_RE.match(stripped)
            if heading_text:
                cleaned_h = _sanitize_for_speech(heading_text.group(2))
                if cleaned_h:
                    points.append(cleaned_h)
            continue
        no_bullet = _MD_BULLET_PREFIX_RE.sub("", stripped)
        cleaned = _sanitize_for_speech(no_bullet)
        if cleaned:
            points.append(cleaned)
    return points


def _parse_source_sections(source_text: str) -> list[dict[str, Any]]:
    """Parse markdown headings and section bodies directly from source_text."""
    raw = str(source_text or "")
    if not raw.strip():
        return []

    lines = raw.splitlines()
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _MD_HEADING_RE.match(stripped)
        if m:
            headings.append((idx, len(m.group(1)), m.group(2).strip()))

    if not headings:
        return []

    levels = {lvl for _, lvl, _ in headings}
    if 2 in levels:
        split_level = 2
    elif 1 in levels:
        split_level = 1
    else:
        split_level = 3

    chapter_markers = [(idx, title) for idx, lvl, title in headings if lvl == split_level]
    if not chapter_markers:
        return []

    sections: list[dict[str, Any]] = []
    for pos, (start_idx, raw_title) in enumerate(chapter_markers):
        end_idx = chapter_markers[pos + 1][0] if pos + 1 < len(chapter_markers) else len(lines)
        body_lines = lines[start_idx + 1 : end_idx]
        raw_section = "\n".join(body_lines).strip()
        title = _sanitize_for_speech(raw_title) or f"Section {pos + 1}"
        scrubbed_section = _scrub_source_briefing(raw_section)
        source_points = _extract_source_points(raw_section)
        section_anchors = anchor_factual_claims(raw_section)
        anchored_claims = [
            _sanitize_for_speech(a.raw)
            for a in section_anchors
            if _sanitize_for_speech(a.raw)
        ]
        sections.append(
            {
                "title": title,
                "source_section": scrubbed_section,
                "source_points": source_points,
                "anchored_claims": anchored_claims,
            }
        )
    return sections


def _build_outline(
    topic: str,
    chapter_count: int,
    sanitized_claims: Sequence[str],
    sanitized_facts: Sequence[str],
    *,
    source_text: str = "",
    parsed_sections: Sequence[Mapping[str, Any]] | None = None,
    allow_template_fallback: bool = False,
) -> list[dict[str, Any]]:
    outline: list[dict[str, Any]] = []
    safe_topic = _sanitize_for_speech(topic) or "modern systems engineering"
    pool = list(sanitized_claims) + list(sanitized_facts)
    source_briefing = _scrub_source_briefing(source_text)
    sections = (
        [dict(s) for s in parsed_sections]
        if parsed_sections is not None
        else _parse_source_sections(source_text)
    )

    if sections:
        normalized: list[dict[str, Any]] = []
        if chapter_count == len(sections):
            normalized = sections
        elif chapter_count < len(sections):
            # Group contiguous sections across chapter_count buckets so zero source material is dropped.
            base, rem = divmod(len(sections), chapter_count)
            cursor = 0
            for b in range(chapter_count):
                size = base + (1 if b < rem else 0)
                bucket = sections[cursor : cursor + size]
                cursor += size
                combined_title = " / ".join(str(s.get("title") or "") for s in bucket if s.get("title"))
                combined_body = "\n\n".join(
                    f"{s.get('title', '')}\n{s.get('source_section', '')}".strip()
                    for s in bucket
                ).strip()
                combined_points: list[str] = []
                combined_claims: list[str] = []
                for s in bucket:
                    combined_points.extend(list(s.get("source_points") or []))
                    combined_claims.extend(list(s.get("anchored_claims") or []))
                normalized.append(
                    {
                        "title": combined_title or f"Section {b + 1}",
                        "source_section": combined_body,
                        "source_points": combined_points,
                        "anchored_claims": combined_claims,
                    }
                )
        else:
            # Map all sections first, then subdivide the longest sections.
            normalized = [dict(s) for s in sections]
            part_counts: dict[str, int] = {str(s.get("title") or ""): 1 for s in normalized}
            while len(normalized) < chapter_count:
                longest_idx = max(
                    range(len(normalized)),
                    key=lambda i: len(normalized[i].get("source_points") or [])
                    + len(str(normalized[i].get("source_section") or "")) // 200,
                )
                parent = normalized[longest_idx]
                base_title = re.sub(r"\s*\(Part \d+\)$", "", str(parent.get("title") or "Section"))
                part_num = part_counts.get(base_title, 1) + 1
                part_counts[base_title] = part_num
                pts = list(parent.get("source_points") or [])
                mid = max(1, len(pts) // 2) if len(pts) > 1 else len(pts)
                sub_pts = pts[mid:] if len(pts) > 1 else pts
                if len(pts) > 1:
                    parent["source_points"] = pts[:mid]
                normalized.append(
                    {
                        "title": f"{base_title} (Part {part_num})",
                        "source_section": str(parent.get("source_section") or ""),
                        "source_points": sub_pts,
                        "anchored_claims": list(parent.get("anchored_claims") or []),
                    }
                )

        for idx, sec in enumerate(normalized):
            sec_title = str(sec.get("title") or f"Chapter {idx + 1}")
            sec_points = [str(p) for p in (sec.get("source_points") or []) if str(p).strip()]
            sec_claims = [str(c) for c in (sec.get("anchored_claims") or []) if str(c).strip()]
            if not sec_claims and pool:
                sec_claims = [pool[idx % len(pool)]]
            beat = sec_points[0] if sec_points else f"unpack the verified facts and mechanics of {sec_title}"
            question = f"What do the verified numbers and evidence in {sec_title} actually prove?"
            outline.append(
                {
                    "index": idx + 1,
                    "title": sec_title,
                    "topic": safe_topic,
                    "beat": beat,
                    "question": question,
                    "anchored_claims": sec_claims,
                    "source_section": str(sec.get("source_section") or ""),
                    "source_points": sec_points,
                    "source_briefing": source_briefing,
                }
            )
        return outline

    if source_briefing:
        # Non-empty source_text without markdown headings: attach scrubbed briefing and paragraph slices.
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", source_briefing) if p.strip()]
        if not paragraphs:
            paragraphs = [source_briefing]
        for idx in range(chapter_count):
            start = (idx * len(paragraphs)) // chapter_count
            end = max(start + 1, ((idx + 1) * len(paragraphs)) // chapter_count)
            slice_paras = paragraphs[start:end] if start < len(paragraphs) else [paragraphs[-1]]
            sec_body = "\n\n".join(slice_paras)
            sec_points = [_sanitize_for_speech(p) for p in slice_paras if _sanitize_for_speech(p)]
            sec_anchors = [
                _sanitize_for_speech(a.raw)
                for a in anchor_factual_claims(sec_body)
                if _sanitize_for_speech(a.raw)
            ]
            if not sec_anchors and pool:
                sec_anchors = [pool[idx % len(pool)]]
            title = (
                f"{safe_topic} — Part {idx + 1}"
                if chapter_count > 1
                else safe_topic
            )
            beat = sec_points[0] if sec_points else f"examine {safe_topic} based on the source briefing"
            question = f"Which concrete facts in this section of {safe_topic} matter most?"
            outline.append(
                {
                    "index": idx + 1,
                    "title": title,
                    "topic": safe_topic,
                    "beat": beat,
                    "question": question,
                    "anchored_claims": sec_anchors,
                    "source_section": sec_body,
                    "source_points": sec_points,
                    "source_briefing": source_briefing,
                }
            )
        return outline

    if not allow_template_fallback:
        raise ValueError(
            "Empty source_text: refusing silent fallback to canned _CHAPTER_BLUEPRINTS "
            "unless allow_template_fallback=True is explicitly passed."
        )

    for idx in range(chapter_count):
        base_title, beat, question = _CHAPTER_BLUEPRINTS[idx % len(_CHAPTER_BLUEPRINTS)]
        if idx < len(_CHAPTER_BLUEPRINTS):
            title = base_title
        else:
            title = f"{base_title} (Part {idx // len(_CHAPTER_BLUEPRINTS) + 1})"

        assigned: list[str] = []
        if pool:
            start = (idx * 2) % len(pool)
            assigned.append(pool[start])
            if len(pool) > 1:
                second = pool[(start + 1) % len(pool)]
                if second != assigned[0]:
                    assigned.append(second)

        outline.append(
            {
                "index": idx + 1,
                "title": title,
                "topic": safe_topic,
                "beat": beat,
                "question": question,
                "anchored_claims": assigned,
                "source_section": "",
                "source_points": [],
                "source_briefing": "",
            }
        )
    return outline


def _build_chapter_system_prompt(
    host_a: str,
    host_b: str = "",
    retired_metaphors: set[str] | None = None,
    *,
    hosts: Sequence[str] | None = None,
    has_source_briefing: bool = False,
    host_personas: Mapping[str, Any] | None = None,
) -> str:
    retired_set = retired_metaphors if retired_metaphors is not None else set()
    retired_text = ", ".join(sorted(retired_set)) if retired_set else "none yet"
    if hosts is not None:
        host_list = _normalize_host_list(hosts)
    else:
        raw_pair = [h for h in (host_a, host_b) if str(h or "").strip()]
        host_list = _normalize_host_list(raw_pair) if raw_pair else list(_DEFAULT_HOSTS[:2])

    grounding_rule = (
        "- CLOSED-WORLD SOURCE GROUNDING (MANDATORY): Discuss ONLY facts, figures, timelines, "
        "hardware, architectures, and events explicitly present in the Source Briefing and "
        "Chapter Source Material. NEVER invent facts, multi-week/month/year timelines "
        "('for weeks', 'for months', 'six months out', 'crunch weeks'), hardware specs, SSD swaps, "
        "fake traffic/request counts, or anecdotes absent from the Source Briefing. "
        "NEVER distort currency/dollar amounts (e.g. '$21,500', '$58,000', '$58K') into item, "
        "bounty, or request counts ('58K bounties', '58,000 items'); always keep '$', 'USD', "
        "or 'dollars' attached to currency amounts.\n"
        if has_source_briefing
        else "- Stay strictly grounded in the provided facts and numbers; NEVER invent fake timelines, "
        "hardware anecdotes, or distort currency amounts into item counts.\n"
    )

    if len(host_list) == 1:
        solo = host_list[0]
        return (
            f"You are writing a sharp, candid solo technical voice memo narrated by {solo}.\n"
            f"Format every spoken paragraph strictly as `**{solo}:** ...`.\n"
            f"Showrunner Law (Helicopter-Over-the-Forest / Anti-Tree-Simulator):\n"
            f"Convey big-picture strategic arcs, vivid mental models, candid self-critique, and "
            f"memorable takeaways while remaining 100% grounded in the real source facts.\n"
            f"Rules:\n"
            f"{grounding_rule}"
            f"- NEVER recite raw PR/issue numbers, CLI flags, environment variable names, or package-manager paths.\n"
            f"- NEVER use TED-talk contrast clichés such as 'not X, it is Y', 'isn't just a', or 'less about X and more about Y'.\n"
            f"- NEVER open a turn with sycophant filler like 'Right,', 'Exactly,', 'Spot on,', 'Great question,', or 'I love that,'.\n"
            f"- NEVER include markdown code blocks, backticks, URLs, hex SHAs, or raw file paths.\n"
            f"- Do NOT reuse any retired metaphor families: {retired_text}.\n"
            f"- Output spoken monologue lines only, with no chapter heading."
        )

    if len(host_list) == 2:
        h_a, h_b = host_list[0], host_list[1]
        personas = dict(host_personas) if isinstance(host_personas, Mapping) else compile_host_personas(h_a, h_b)
        persona_block = (
            f"Positional Host Personas (ACTIVE — {personas.get('turn_rule', 'a_1 -> a_2 -> a_1 -> a_2')}):\n"
            f"- {h_a} (a_1, {personas.get('a1_pole_code', '++-++')}): {personas.get('a1_prompt', '')}\n"
            f"- {h_b} (a_2, {personas.get('a2_pole_code', '+-+-+')}): {personas.get('a2_prompt', '')}\n"
            f"- Close every chapter/act on {h_b} (a_2) with a decisive synthesis beat.\n"
        )
        return (
            f"You are writing a sharp, natural, dry-witted technical podcast dialogue between "
            f"{h_a} and {h_b} in the style of Dwarkesh, Acquired, and oxide and friends.\n"
            f"{persona_block}"
            f"Showrunner Law (Helicopter-Over-the-Forest / Anti-Tree-Simulator):\n"
            f"A Humanizer podcast is a helicopter ride over the forest with two witty, candid friends "
            f"representing the swarm — NEVER a tree simulator or spoken changelog. Convey big-picture "
            f"strategic arcs, vivid mental models, candid self-critique, and memorable takeaways that "
            f"the listener's brain retains and enjoys, while remaining 100% grounded in the real source "
            f"facts (zero invented backstories/timelines).\n"
            f"Rules:\n"
            f"{grounding_rule}"
            f"- NEVER recite raw PR/issue numbers (e.g. 'PR #3045', 'issue 3035'), CLI flags ('--flag'), "
            f"environment variable names ('PATH', 'PYTHONPATH'), or package-manager path lists; "
            f"translate technical receipts into macro strategic cause-and-effect.\n"
            f"- Format every spoken turn strictly as `**{h_a}:** ...` or `**{h_b}:** ...`.\n"
            f"- Alternate turns with roughly balanced 50/50 speaking time.\n"
            f"- Hosts disagree constructively, ask blunt skeptical engineering questions, and cite concrete numbers.\n"
            f"- NEVER use TED-talk contrast clichés such as 'not X, it is Y', 'isn't just a', or 'less about X and more about Y'.\n"
            f"- NEVER open a turn with sycophant filler like 'Right,', 'Exactly,', 'Spot on,', 'Great question,', or 'I love that,'.\n"
            f"- NEVER include markdown code blocks, backticks, URLs, hex SHAs, or raw file paths.\n"
            f"- Do NOT reuse any retired metaphor families: {retired_text}.\n"
            f"- Output spoken dialogue lines only, with no chapter heading."
        )

    # 3+ host panel / roundtable
    host_names_joined = ", ".join(host_list[:-1]) + f", and {host_list[-1]}"
    role_lines = "\n".join(
        f"- {name} ({_PANEL_ROLE_SPECS[idx % len(_PANEL_ROLE_SPECS)][0]}): "
        f"{_PANEL_ROLE_SPECS[idx % len(_PANEL_ROLE_SPECS)][1]}."
        for idx, name in enumerate(host_list)
    )
    prefix_list = ", ".join(f"`**{name}:** ...`" for name in host_list)
    return (
        f"You are writing a sharp, natural, dry-witted technical roundtable podcast between "
        f"{host_names_joined} in the style of Dwarkesh, Acquired, and oxide and friends.\n"
        f"Panel Host Roles:\n{role_lines}\n"
        f"Showrunner Law (Helicopter-Over-the-Forest / Anti-Tree-Simulator):\n"
        f"Convey big-picture strategic arcs, vivid mental models, candid self-critique, and "
        f"memorable takeaways while remaining 100% grounded in the real source facts.\n"
        f"Rules:\n"
        f"{grounding_rule}"
        f"- NEVER recite raw PR/issue numbers, CLI flags, environment variable names, or package-manager paths.\n"
        f"- Format every spoken turn strictly as one of: {prefix_list}.\n"
        f"- Give EVERY host balanced speaking turns across the chapter.\n"
        f"- Hosts disagree constructively, ask blunt skeptical engineering questions, and cite concrete numbers.\n"
        f"- NEVER use TED-talk contrast clichés such as 'not X, it is Y', 'isn't just a', or 'less about X and more about Y'.\n"
        f"- NEVER open a turn with sycophant filler like 'Right,', 'Exactly,', 'Spot on,', 'Great question,', or 'I love that,'.\n"
        f"- NEVER include markdown code blocks, backticks, URLs, hex SHAs, or raw file paths.\n"
        f"- Do NOT reuse any retired metaphor families: {retired_text}.\n"
        f"- Output spoken dialogue lines only, with no chapter heading."
    )


def _generate_chapter_deterministic(
    chapter: Mapping[str, Any],
    host_a: str,
    host_b: str = "",
    target_words: int = 150,
    *,
    host_list: Sequence[str] | None = None,
) -> str:
    if host_list is not None:
        eff_hosts = _normalize_host_list(host_list)
    else:
        raw_pair = [h for h in (host_a, host_b) if str(h or "").strip()]
        eff_hosts = _normalize_host_list(raw_pair) if raw_pair else list(_DEFAULT_HOSTS[:2])

    n_hosts = len(eff_hosts)
    idx = int(chapter.get("index") or 1)
    safe_topic = _sanitize_for_speech(str(chapter.get("topic") or "this system"))
    safe_title = _sanitize_for_speech(str(chapter.get("title") or safe_topic))
    beat = _sanitize_for_speech(str(chapter.get("beat") or "tracing core behavior"))
    question = _sanitize_for_speech(
        str(chapter.get("question") or "which invariant fails first under load?")
    )
    claims = [
        _sanitize_for_speech(str(c))
        for c in (chapter.get("anchored_claims") or [])
        if _sanitize_for_speech(str(c))
    ]
    source_points = [
        _sanitize_for_speech(str(p))
        for p in (chapter.get("source_points") or [])
        if _sanitize_for_speech(str(p))
    ]
    if not source_points and str(chapter.get("source_section") or "").strip():
        source_points = _extract_source_points(str(chapter.get("source_section") or ""))

    claim_phrase = claims[0] if claims else f"the baseline target for {safe_topic}"

    lines: list[str] = []
    words = 0
    turn = 0
    min_words = max(1, target_words)

    if source_points:
        source_frame_pools: tuple[tuple[str, ...], ...] = (
            (
                "Looking directly at {title}: {point}.",
                "The verified briefing for {title} notes that {point}.",
                "One concrete detail in {title} stands out: {point}.",
                "On the evidence side for {title}, {point}.",
            ),
            (
                "That matters for {title} because {point}.",
                "Pushing on that detail in {title}: {point}.",
                "Keeping the numbers exact for {title}, {point}.",
                "The practical takeaway in {title} is clear: {point}.",
            ),
            (
                "Operationally, {title} highlights a clear checkpoint: {point}.",
                "From a reliability view on {title}, {point}.",
                "When auditing {title} after a run, {point}.",
                "The runtime receipt for {title} confirms that {point}.",
            ),
            (
                "For teams adopting {title}, the plain takeaway is simple: {point}.",
                "On developer clarity in {title}, {point}.",
                "Stepping back from the internals of {title}, {point}.",
                "The user-facing impact of {title} comes down to one fact: {point}.",
            ),
        )
        while words < min_words or turn < n_hosts:
            slot = turn % n_hosts
            speaker = eff_hosts[slot]
            frames = source_frame_pools[0 if n_hosts == 1 else slot % len(source_frame_pools)]
            pt1 = source_points[turn % len(source_points)]
            pt2 = source_points[(turn + 1) % len(source_points)]
            s1 = frames[turn % len(frames)].format(title=safe_title, point=pt1)
            if len(source_points) > 1:
                s2 = frames[(turn + 1) % len(frames)].format(title=safe_title, point=pt2)
                body = _sanitize_for_speech(f"{s1} {s2}")
            else:
                body = _sanitize_for_speech(s1)
            line = f"**{speaker}:** {body}"
            lines.append(line)
            words += _count_words(body)
            turn += 1
            if turn > 400:
                break
        return "\n\n".join(lines)

    angle_pools: tuple[tuple[str, ...], ...] = (
        _DETERMINISTIC_HOST_A_ANGLES,
        _DETERMINISTIC_HOST_B_ANGLES,
        _DETERMINISTIC_HOST_C_ANGLES,
        _DETERMINISTIC_HOST_D_ANGLES,
    )
    while words < min_words or turn < n_hosts:
        slot = turn % n_hosts
        speaker = eff_hosts[slot]
        templates = angle_pools[0 if n_hosts == 1 else slot % len(angle_pools)]
        tmpl_idx = (idx * 3 + turn) % len(templates)
        current_claim = claims[turn % len(claims)] if claims else claim_phrase
        sentence = templates[tmpl_idx].format(
            topic=safe_topic,
            beat=beat,
            question=question,
            claim_phrase=current_claim,
        )
        next_idx = (tmpl_idx + 1) % len(templates)
        follow = templates[next_idx].format(
            topic=safe_topic,
            beat=beat,
            question=question,
            claim_phrase=current_claim,
        )
        body = _sanitize_for_speech(f"{sentence} {follow}")
        line = f"**{speaker}:** {body}"
        lines.append(line)
        words += _count_words(body)
        turn += 1
        if turn > 400:
            break

    return "\n\n".join(lines)


def _generate_chapter_llm(
    chapter: Mapping[str, Any],
    host_a: str,
    host_b: str,
    target_words: int,
    retired_metaphors: set[str],
    caller: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    hosts: Sequence[str] | None = None,
    host_personas: Mapping[str, Any] | None = None,
) -> str:
    if hosts is not None:
        eff_hosts = _normalize_host_list(hosts)
    else:
        raw_pair = [h for h in (host_a, host_b) if str(h or "").strip()]
        eff_hosts = _normalize_host_list(raw_pair) if raw_pair else list(_DEFAULT_HOSTS[:2])
    source_section = str(chapter.get("source_section") or "").strip()
    source_briefing = str(chapter.get("source_briefing") or "").strip()
    has_source_briefing = bool(source_section or source_briefing)
    sys_prompt = _build_chapter_system_prompt(
        eff_hosts[0],
        eff_hosts[1] if len(eff_hosts) >= 2 else "",
        retired_metaphors,
        hosts=eff_hosts,
        has_source_briefing=has_source_briefing,
        host_personas=host_personas if len(eff_hosts) == 2 else None,
    )
    claims_text = "; ".join(str(c) for c in (chapter.get("anchored_claims") or [])) or "none"
    prompt_parts = [
        f"Chapter {chapter['index']}: {chapter['title']}",
        f"Topic: {chapter['topic']}",
        f"Beat: {chapter['beat']}",
        f"Skeptical question to debate: {chapter['question']}",
        f"Concrete facts/numbers to weave in naturally: {claims_text}",
    ]
    if source_section:
        prompt_parts.append(
            f"\n=== CHAPTER SOURCE MATERIAL (STRICT CLOSED-WORLD GROUNDING) ===\n{source_section}"
        )
    if source_briefing:
        prompt_parts.append(
            f"\n=== FULL EPISODE SOURCE BRIEFING (CONTEXT ONLY — DO NOT INVENT FACTS OUTSIDE THIS) ===\n{source_briefing}"
        )
    if len(eff_hosts) == 1:
        start_hint = f"Start immediately with **{eff_hosts[0]}:**."
        continue_hint = f"using **{eff_hosts[0]}:** turns"
    elif len(eff_hosts) == 2:
        start_hint = f"Start immediately with **{eff_hosts[0]}:** or **{eff_hosts[1]}:**."
        continue_hint = f"using **{eff_hosts[0]}:** and **{eff_hosts[1]}:** turns"
    else:
        labels = ", ".join(f"**{h}:**" for h in eff_hosts)
        start_hint = f"Start immediately with one of {labels}."
        continue_hint = f"cycling across {labels} turns"
    prompt_parts.append(
        f"\nTarget length: approximately {target_words} words.\n{start_hint}"
    )
    user_prompt = "\n".join(prompt_parts)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]

    try:
        resp = caller(
            {
                "model": OPENROUTER_MODEL,
                "messages": messages,
                "temperature": 0.35,
            }
        )
        chapter_text = _extract_llm_content(resp)
    except Exception:
        return ""

    if not chapter_text:
        return ""

    min_target = int(0.85 * max(1, target_words))
    current_words = _count_words(chapter_text)

    for _ in range(_MAX_CONTINUATIONS):
        if current_words >= min_target:
            break
        remaining = max(80, target_words - current_words)
        messages.append({"role": "assistant", "content": chapter_text})
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Continue this exact conversation naturally for about {remaining} more words "
                    f"{continue_hint}. Stay strictly closed-world "
                    f"grounded in the Source Briefing with zero invented timelines, hardware, "
                    f"or currency-to-count distortions. Do not repeat earlier points, "
                    f"contrast clichés, sycophant openers, code, URLs, paths, or retired metaphors."
                ),
            }
        )
        try:
            cont_resp = caller(
                {
                    "model": OPENROUTER_MODEL,
                    "messages": messages,
                    "temperature": 0.35,
                }
            )
            addition = _extract_llm_content(cont_resp)
        except Exception:
            break
        if not addition:
            break
        next_words = _count_words(addition)
        if next_words <= 0:
            break
        chapter_text = f"{chapter_text}\n\n{addition}"
        new_total = _count_words(chapter_text)
        if new_total <= current_words:
            break
        current_words = new_total

    return chapter_text.strip()


def _scrub_egress_for_repair(text: str) -> str:
    """Strip URLs, query tokens, secrets, and user paths before any outbound LLM repair call."""
    cleaned = scrub_egress_text(str(text or ""))
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _WIN_PATH_RE.sub("", cleaned)
    cleaned = _UNIX_USER_PATH_RE.sub("", cleaned)
    cleaned = _HEX_SHA_RE.sub("", cleaned)
    cleaned = _HEX_WORD_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "")
    return cleaned


_ANY_SPEAKER_TURN_RE = re.compile(
    r"^(?:-\s*)?(?:\*\*)?(?:\[)?"
    r"([A-Z][A-Za-z0-9'.-]*(?:\s+[A-Z][A-Za-z0-9'.-]*){0,3})"
    r"(?:\])?(?:\*\*)?:(?:\*\*)?\s*(?:\*\*)?(.+)$"
)


def _count_grounding_anchors(
    source_text: str,
    outline: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """Count source grounding anchors using the same basis as ``audit_source_grounding``."""
    src = source_text or ""
    if not src.strip():
        return 0
    source_outline = [
        ch
        for ch in (outline or [])
        if isinstance(ch, Mapping) and str(ch.get("source_section") or "").strip()
    ]
    if source_outline:
        total = 0
        for idx, ch in enumerate(source_outline):
            ch_title = str(ch.get("title") or f"Chapter {idx + 1}")
            ch_source = str(ch.get("source_section") or "")
            total += len(_extract_source_anchors(ch_source, ch_title))
        return total
    return len(_extract_source_anchors(src))


def _calibrate_min_anchor_recall(
    *,
    min_minutes: int,
    max_minutes: int | None,
    target_total_words: int,
    wpm: int,
    anchor_count: int,
    base_min_recall: float = _BASE_MIN_ANCHOR_RECALL,
    min_floor_recall: float = _MIN_SCALED_ANCHOR_RECALL,
    full_length_minutes: float = _FULL_LENGTH_GROUNDING_MINUTES,
    spoken_words_per_anchor: float = _SPOKEN_WORDS_PER_ANCHOR,
) -> tuple[float, dict[str, Any]]:
    """Scale ``min_anchor_recall`` proportionally for short episodes against large dossiers.

    Preserves full-length rigor (``base_min_recall``) for normal episodes and small
    dossiers, and enforces a positive floor so ungrounded short episodes still fail closed.
    """
    eff_wpm = max(1, int(wpm))
    if target_total_words > 0:
        budget_words = int(target_total_words)
    elif max_minutes is not None and int(max_minutes) > 0:
        budget_words = int(max_minutes) * eff_wpm
    else:
        budget_words = max(1, int(min_minutes)) * eff_wpm
    budget_minutes = float(budget_words) / float(eff_wpm)

    if anchor_count <= 0 or budget_minutes >= float(full_length_minutes):
        return float(base_min_recall), {
            "mode": "full_rigor",
            "anchor_count": max(0, int(anchor_count)),
            "budget_words": budget_words,
            "budget_minutes": round(budget_minutes, 2),
            "base_min_anchor_recall": float(base_min_recall),
            "calibrated_min_anchor_recall": float(base_min_recall),
        }

    feasible_anchors = float(budget_words) / max(1.0, float(spoken_words_per_anchor))
    feasible_recall = feasible_anchors / float(anchor_count)
    calibrated = min(
        float(base_min_recall),
        max(float(min_floor_recall), round(feasible_recall, 4)),
    )
    return calibrated, {
        "mode": "short_budget_scaled" if calibrated < float(base_min_recall) else "full_rigor",
        "anchor_count": int(anchor_count),
        "budget_words": budget_words,
        "budget_minutes": round(budget_minutes, 2),
        "base_min_anchor_recall": float(base_min_recall),
        "calibrated_min_anchor_recall": calibrated,
    }


def _evaluate_script_completeness(
    script: str,
    *,
    hosts: Sequence[str],
    min_minutes: int,
    wpm: int,
) -> dict[str, Any]:
    """Fail-closed completeness and host participation gate."""
    word_count = _count_words(script)
    min_word_floor = int(0.75 * min_minutes * wpm) if int(min_minutes) >= 1 else 0
    speaker_turns: dict[str, int] = {}
    for raw_line in (script or "").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ANY_SPEAKER_TURN_RE.match(stripped)
        if m and m.group(2).strip():
            speaker = m.group(1).strip()
            speaker_turns[speaker] = speaker_turns.get(speaker, 0) + 1

    eff_hosts = list(hosts)
    total_turns = sum(speaker_turns.values())
    reasons: list[str] = []
    if len(eff_hosts) == 1:
        if len(speaker_turns) < 1:
            reasons.append("empty_script: distinct_hosts=0 < 1")
    elif len(eff_hosts) >= 2:
        expected = len(eff_hosts)
        if len(speaker_turns) < expected:
            reasons.append(
                f"single_host_script: distinct_hosts={len(speaker_turns)} < {expected}"
                if len(speaker_turns) < 2
                else f"missing_panel_hosts: distinct_hosts={len(speaker_turns)} < {expected}"
            )
        elif total_turns > 0:
            min_share = 0.20 if expected == 2 else max(0.08, 0.5 / float(expected))
            for speaker, count in speaker_turns.items():
                share = float(count) / float(total_turns)
                if share < min_share:
                    reasons.append(
                        f"single_host_script: host '{speaker}' share={share:.2f} < {min_share:.2f}"
                        if expected == 2
                        else f"unbalanced_panel_host: host '{speaker}' share={share:.2f} < {min_share:.2f}"
                    )
                    break

    if min_word_floor > 0 and word_count < min_word_floor:
        reasons.append(
            f"script_below_word_budget: word_count={word_count} < floor={min_word_floor}"
        )

    return {
        "ok": len(reasons) == 0,
        "word_count": word_count,
        "min_word_floor": min_word_floor,
        "speaker_turns": speaker_turns,
        "distinct_hosts": len(speaker_turns),
        "reasons": reasons,
    }


def _attempt_llm_line_repair(
    script: str,
    findings: Sequence[Mapping[str, Any]],
    caller: Callable[[dict[str, Any]], dict[str, Any]],
    host_a: str,
    host_b: str = "",
    *,
    hosts: Sequence[str] | None = None,
) -> str:
    if hosts is not None:
        eff_hosts = _normalize_host_list(hosts)
    else:
        raw_pair = [h for h in (host_a, host_b) if str(h or "").strip()]
        eff_hosts = _normalize_host_list(raw_pair) if raw_pair else list(_DEFAULT_HOSTS[:2])
    prefix_desc = " or ".join(f"**{h}:**" for h in eff_hosts)
    lines = script.splitlines()
    target_indices: list[int] = []
    seen: set[int] = set()
    for item in findings:
        ln = item.get("line_number")
        if isinstance(ln, int) and 1 <= ln <= len(lines) and ln - 1 not in seen:
            seen.add(ln - 1)
            target_indices.append(ln - 1)
    if not target_indices:
        return script

    target_indices = target_indices[:25]
    numbered = "\n".join(
        f"{idx + 1}: {_scrub_egress_for_repair(lines[idx])}" for idx in target_indices
    )
    issues = "\n".join(
        f"- Line {item.get('line_number')}: {item.get('kind')} ({_scrub_egress_for_repair(str(item.get('detail', '')))})"
        for item in findings[:25]
    )

    try:
        resp = caller(
            {
                "model": OPENROUTER_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"Rewrite only the numbered podcast dialogue lines to fix every flagged slop issue. "
                            f"Keep speaker prefixes ({prefix_desc}). Remove contrast clichés, "
                            f"sycophant openers, repeated metaphors, URLs, backticks, hex SHAs, and file paths. "
                            f"Return ONLY lines formatted as `<line_number>: <rewritten_line>`."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Issues:\n{issues}\n\nLines:\n{numbered}",
                    },
                ],
                "temperature": 0.4,
            }
        )
        raw = _extract_llm_content(resp)
    except Exception:
        return script

    if not raw:
        return script

    updated = list(lines)
    changed = False
    valid_set = set(target_indices)
    for out_line in raw.splitlines():
        m = re.match(r"^\s*(\d+):\s*(.+?)\s*$", out_line)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        replacement = m.group(2).strip()
        if idx in valid_set and replacement:
            if _SPEAKER_LINE_RE.match(lines[idx]) and not _SPEAKER_LINE_RE.match(replacement):
                orig_match = _SPEAKER_LINE_RE.match(lines[idx])
                if orig_match:
                    replacement = f"**{orig_match.group(1).strip()}:** {replacement}"
            if replacement != updated[idx]:
                updated[idx] = replacement
                changed = True

    return "\n".join(updated) if changed else script


def _repair_metaphor_repetition_lines(
    script: str,
    findings: Sequence[Mapping[str, Any]],
) -> str:
    lines = script.splitlines()
    if not lines:
        return script
    changed = False
    for item in findings:
        if item.get("kind") != "metaphor_repetition":
            continue
        detail = str(item.get("detail") or "")
        match = _METAPHOR_FAMILY_DETAIL_RE.search(detail)
        ln = item.get("line_number")
        if not match or not isinstance(ln, int) or not (1 <= ln <= len(lines)):
            continue
        family = match.group(1).strip()
        if not family:
            continue
        idx = ln - 1
        repaired = repair_slop_deterministic(lines[idx], retired_metaphors={family})
        if repaired != lines[idx]:
            lines[idx] = repaired
            changed = True
    if not changed:
        return script
    trailing = "\n" if script.endswith("\n") else ""
    return "\n".join(lines) + trailing


def _extract_jev_grounding_signal(payload: Any) -> tuple[Any, bool]:
    """Extract invents_unsupported_facts_or_timelines value and boolean flag from Jev output."""
    if not isinstance(payload, Mapping):
        return None, False

    raw_val: Any = None
    if "invents_unsupported_facts_or_timelines" in payload:
        raw_val = payload["invents_unsupported_facts_or_timelines"]
    elif isinstance(payload.get("answers"), Mapping) and (
        "invents_unsupported_facts_or_timelines" in payload["answers"]
    ):
        raw_val = payload["answers"]["invents_unsupported_facts_or_timelines"]

    if raw_val is None:
        return None, False

    if isinstance(raw_val, Mapping):
        for key in ("noul", "probability", "p", "value"):
            if key in raw_val:
                raw_val = raw_val[key]
                break

    if isinstance(raw_val, bool):
        return raw_val, raw_val
    if isinstance(raw_val, (int, float)):
        return float(raw_val), float(raw_val) >= 0.70
    return raw_val, False


def _chunk_text(text: str, *, chunk_size: int = 3500, overlap: int = 250) -> list[str]:
    """Split text into overlapping sequential chunks so full episodes are checked without blind truncation."""
    raw = str(text or "")
    if not raw:
        return []
    if len(raw) <= chunk_size:
        return [raw]
    chunks: list[str] = []
    step = max(1, chunk_size - max(0, overlap))
    start = 0
    while start < len(raw):
        end = min(len(raw), start + chunk_size)
        chunks.append(raw[start:end])
        if end >= len(raw):
            break
        start += step
    return chunks


def _run_jev_listenability_check(
    script: str,
    topic: str,
    chapter_count: int,
    *,
    deterministic: bool,
    jev_fn: Callable[..., Any] | None,
    source_text: str = "",
    chunk_size: int = 3500,
    chunk_overlap: int = 250,
) -> dict[str, Any]:
    """Run chunked full-episode S1 Jev listenability & grounding checks (zero blind truncation)."""
    has_source = bool((source_text or "").strip())
    source_clean = _scrub_source_briefing(source_text) if has_source else ""
    script_chunks = _chunk_text(script or "", chunk_size=chunk_size, overlap=chunk_overlap) or [""]
    source_chunks = _chunk_text(source_clean, chunk_size=chunk_size, overlap=chunk_overlap) if has_source else []
    model_slug = resolve_jev_model_slug()

    if jev_fn is not None:
        chunk_receipts: list[dict[str, Any]] = []
        worst_val: Any = None
        any_flagged = False
        last_result: Any = None
        try:
            for idx, s_chunk in enumerate(script_chunks):
                meta: dict[str, Any] = {
                    "topic": topic,
                    "chapters": chapter_count,
                    "chunk_index": idx,
                    "chunk_count": len(script_chunks),
                    "model": model_slug,
                }
                if has_source:
                    src_chunk = source_chunks[min(idx, len(source_chunks) - 1)]
                    meta["source_excerpt"] = src_chunk
                    meta["source_chunk_count"] = len(source_chunks)
                raw = jev_fn(s_chunk, meta)
                result_obj = dict(raw) if isinstance(raw, Mapping) else raw
                last_result = result_obj
                g_val, g_flagged = _extract_jev_grounding_signal(result_obj)
                if g_flagged:
                    any_flagged = True
                if isinstance(g_val, (int, float)) and not isinstance(g_val, bool):
                    if worst_val is None or float(g_val) > float(worst_val):
                        worst_val = float(g_val)
                elif g_val is not None and worst_val is None:
                    worst_val = g_val
                chunk_receipts.append(
                    {
                        "chunk_index": idx,
                        "chunk_chars": len(s_chunk),
                        "grounding_noul_value": g_val,
                        "grounding_flagged": g_flagged,
                    }
                )
            return {
                "status": "ok",
                "backend": "custom_jev_fn",
                "model": model_slug,
                "hosted_jev_invoked": True,
                "chunk_count": len(script_chunks),
                "source_chunk_count": len(source_chunks),
                "chunk_receipts": chunk_receipts,
                "result": last_result,
                "grounding_noul_value": worst_val,
                "grounding_flagged": any_flagged,
            }
        except Exception as exc:
            return {
                "status": "error",
                "backend": "custom_jev_fn",
                "model": model_slug,
                "hosted_jev_invoked": False,
                "chunk_count": len(script_chunks),
                "reason": f"{type(exc).__name__}: {exc}",
                "grounding_noul_value": None,
                "grounding_flagged": False,
            }

    if deterministic:
        return {
            "status": "skipped",
            "backend": "offline_deterministic",
            "model": model_slug,
            "reason": "deterministic_mode",
            "chunk_count": len(script_chunks),
            "source_chunk_count": len(source_chunks),
            "hosted_jev_invoked": False,
            "grounding_noul_value": None,
            "grounding_flagged": False,
        }

    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

        chunk_receipts = []
        worst_val = None
        any_flagged = False
        any_ok = False
        total_cost = 0.0
        last_answer: Any = None
        answered_model: str | None = model_slug
        last_status = "error"
        last_reason: str | None = None

        for idx, s_chunk in enumerate(script_chunks):
            excerpt = scrub_egress_text(s_chunk)
            state: dict[str, Any] = {
                "topic": scrub_egress_text(topic),
                "excerpt": excerpt,
                "chapters": chapter_count,
                "chunk_index": idx,
                "chunk_count": len(script_chunks),
            }
            questions: list[dict[str, Any]] = [
                {
                    "id": "listenability",
                    "type": "score",
                    "instructions": (
                        "Rate the spoken listenability, natural pacing, and freedom from "
                        "cliché phrasing of this two-host technical podcast excerpt."
                    ),
                }
            ]
            if has_source:
                src_chunk = source_chunks[min(idx, len(source_chunks) - 1)]
                state["source_excerpt"] = src_chunk
                questions.append(
                    {
                        "id": "invents_unsupported_facts_or_timelines",
                        "type": "noul",
                        "instructions": (
                            "Compare excerpt against source_excerpt. Does the podcast script excerpt "
                            "invent unsupported facts, multi-week or multi-month timelines, hardware specs, "
                            "fake incidents, or distort currency amounts into item counts absent from "
                            "source_excerpt? True means hallucinated/ungrounded; False means grounded."
                        ),
                    }
                )
            decision = ask_s1_pack(
                state,
                questions,
                caller_scope="fractalpus.humanizer.longform_podcast_portal",
            )
            c_status = str(getattr(decision, "status", "error"))
            last_status = c_status
            if c_status == "ok":
                any_ok = True
            answered_model = getattr(decision, "answered_model", None) or answered_model
            c_cost = getattr(decision, "estimated_cost_usd", None)
            if isinstance(c_cost, (int, float)):
                total_cost += float(c_cost)
            last_reason = getattr(decision, "skipped_reason", None)
            answer = getattr(decision, "answer", None)
            last_answer = answer
            g_val, g_flagged = _extract_jev_grounding_signal(answer)
            if g_flagged:
                any_flagged = True
            if isinstance(g_val, (int, float)) and not isinstance(g_val, bool):
                if worst_val is None or float(g_val) > float(worst_val):
                    worst_val = float(g_val)
            elif g_val is not None and worst_val is None:
                worst_val = g_val
            chunk_receipts.append(
                {
                    "chunk_index": idx,
                    "chunk_chars": len(s_chunk),
                    "status": c_status,
                    "grounding_noul_value": g_val,
                    "grounding_flagged": g_flagged,
                }
            )

        return {
            "status": "ok" if any_ok else last_status,
            "backend": "hosted_jev",
            "model": model_slug,
            "answered_model": answered_model,
            "estimated_cost_usd": round(total_cost, 8),
            "reason": last_reason,
            "answer": last_answer,
            "chunk_count": len(script_chunks),
            "source_chunk_count": len(source_chunks),
            "chunk_receipts": chunk_receipts,
            "hosted_jev_invoked": any_ok,
            "grounding_noul_value": worst_val,
            "grounding_flagged": any_flagged,
        }
    except Exception as exc:
        return {
            "status": "error",
            "backend": "hosted_jev",
            "model": model_slug,
            "chunk_count": len(script_chunks),
            "reason": f"{type(exc).__name__}: {exc}",
            "hosted_jev_invoked": False,
            "grounding_noul_value": None,
            "grounding_flagged": False,
        }


def _invoke_render_episode(
    script_path: Path,
    out_dir: Path,
    *,
    min_minutes: int,
    voices: Sequence[str],
    wpm: int,
    speed: float,
    workers: int,
    tts_provider: str = "auto",
    qa_receipt: Any = None,
    source_text: str | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "min_minutes": min_minutes,
        "voices": voices,
        "wpm": wpm,
        "speed": speed,
    }
    params = inspect.signature(render_episode).parameters
    if "workers" in params:
        kwargs["workers"] = workers
    if "tts_provider" in params:
        kwargs["tts_provider"] = tts_provider
    if "qa_receipt" in params and qa_receipt is not None:
        kwargs["qa_receipt"] = qa_receipt
    if "source_text" in params and source_text is not None:
        kwargs["source_text"] = source_text
    return render_episode(script_path, out_dir, **kwargs)


def build_recent_changes_dossier(
    repo_root: Path | str,
    *,
    commit_limit: int = 20,
    pr_limit: int = 10,
    timeout_seconds: float = 10.0,
) -> str:
    """Build a grounded markdown dossier of recent git commits and merged PRs.

    Returns ``""`` when neither commits nor merged PRs can be collected so callers
    fail closed instead of silently falling back to canned blueprints.
    """
    root = Path(repo_root)
    if not root.exists():
        return ""

    effective_commit_limit = max(1, int(commit_limit))
    effective_pr_limit = max(1, int(pr_limit))
    effective_timeout = max(0.1, float(timeout_seconds))

    commits: list[str] = []
    has_remote = False
    try:
        log_proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "log",
                "-n",
                str(effective_commit_limit),
                "--no-merges",
                "--date=short",
                "--pretty=format:%h|%ad|%an|%s",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
            check=False,
        )
        if log_proc.returncode == 0 and log_proc.stdout.strip():
            for raw_line in log_proc.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split("|", 3)
                if len(parts) == 4:
                    sha, date_str, author, subject = (p.strip() for p in parts)
                    if sha and subject:
                        commits.append(f"- `{sha}` ({date_str}, {author}): {subject}")
                else:
                    commits.append(f"- {line}")
    except (OSError, subprocess.TimeoutExpired):
        commits = []

    try:
        remote_proc = subprocess.run(
            ["git", "-C", str(root), "remote"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(effective_timeout, 5.0),
            check=False,
        )
        has_remote = remote_proc.returncode == 0 and bool(remote_proc.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        has_remote = False

    prs: list[str] = []
    if has_remote:
        try:
            pr_proc = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "merged",
                    "--limit",
                    str(effective_pr_limit),
                    "--json",
                    "number,title,mergedAt",
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(effective_timeout, 5.0),
                check=False,
            )
            if pr_proc.returncode == 0 and pr_proc.stdout.strip():
                parsed = json.loads(pr_proc.stdout)
                if isinstance(parsed, list):
                    for item in parsed:
                        if not isinstance(item, Mapping):
                            continue
                        num = item.get("number")
                        title = str(item.get("title") or "").strip()
                        merged_at = str(item.get("mergedAt") or "").strip()
                        date_part = merged_at[:10] if len(merged_at) >= 10 else merged_at
                        if num is not None and title:
                            date_suffix = f" ({date_part})" if date_part else ""
                            prs.append(f"- PR #{num}{date_suffix}: {title}")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
            prs = []

    if not commits and not prs:
        return ""

    sections: list[str] = []
    if commits:
        sections.append("## Recent Commits\n\n" + "\n".join(commits))
    if prs:
        sections.append("## Recent Pull Requests\n\n" + "\n".join(prs))
    return "\n\n".join(sections).strip() + "\n"


def produce_longform_podcast(
    *,
    topic: str,
    out_dir: Path | str,
    source_text: str = "",
    repo_root: Path | str = ".",
    min_minutes: int = 45,
    max_minutes: int | None = None,
    chapters: int | None = None,
    wpm: int = 148,
    hosts: Sequence[str] = ("Maya", "Leo"),
    host_count: int | None = None,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    speed: float = 1.0,
    workers: int = 3,
    tone: str = "analytical",
    technical_level: str = "senior",
    scope: str = "deep_dive",
    tts_provider: str = "auto",
    style_notes: str = "",
    render: bool = True,
    deterministic: bool = False,
    allow_template_fallback: bool | None = None,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    jev_fn: Callable[..., Any] | None = None,
    render_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce a long-form 1..N-host technical podcast with zero-slop verification."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    eff_host_count = max(1, int(host_count)) if host_count is not None else max(1, len(list(hosts)))
    host_list = _normalize_host_list(hosts, host_count=eff_host_count)
    host_a = host_list[0]
    host_b = host_list[1] if len(host_list) >= 2 else host_list[0]
    voice_list = _normalize_voices_for_hosts(voices, eff_host_count)
    host_personas = compile_host_personas(host_a, host_b) if eff_host_count == 2 else {
        "mode": "SOLO" if eff_host_count == 1 else "PANEL",
        "hosts": list(host_list),
        "host_count": eff_host_count,
    }

    # Stage 1 — Repo Investigation
    is_recent_changes_scope = str(scope or "").strip().lower() == "recent_changes"
    if is_recent_changes_scope and not str(source_text or "").strip():
        source_text = build_recent_changes_dossier(repo_root)
    anchors = anchor_factual_claims(source_text)
    dossier = run_readonly_investigation(
        topic,
        source_text,
        repo_root,
        client_fn=client_fn,
        deterministic=deterministic,
    )
    sanitized_claims = [
        _sanitize_for_speech(a.raw) for a in anchors if _sanitize_for_speech(a.raw)
    ]
    sanitized_facts = [
        _sanitize_for_speech(f) for f in dossier.facts_verified if _sanitize_for_speech(f)
    ]
    parsed_sections = _parse_source_sections(source_text)
    if chapters is None:
        effective_chapters = len(parsed_sections) if parsed_sections else 9
    else:
        effective_chapters = max(1, int(chapters))

    # Stage 2 — Showrunner Multi-Chapter Outline
    plan = plan_episode(
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        wpm=wpm,
        chapters=effective_chapters,
        buffer_minutes=5,
        host_count=eff_host_count,
        hosts=host_list,
        tone=tone,
        technical_level=technical_level,
        scope=scope,
    )
    raw_chapters = plan.get("chapters")
    plan_chapters = raw_chapters if isinstance(raw_chapters, list) else []
    raw_chapter_count = plan.get("chapter_count")
    if isinstance(raw_chapter_count, int) and not isinstance(raw_chapter_count, bool):
        chapter_count = max(1, int(raw_chapter_count))
    elif plan_chapters:
        chapter_count = max(1, len(plan_chapters))
    elif isinstance(raw_chapters, int) and not isinstance(raw_chapters, bool):
        chapter_count = max(1, int(raw_chapters))
    else:
        chapter_count = max(1, int(effective_chapters))

    target_total_words = int(plan.get("target_total_words", (min_minutes + 5) * wpm))
    if plan.get("target_words_per_chapter") is not None:
        target_words_per_chapter = max(1, int(plan["target_words_per_chapter"]))
    else:
        target_words_per_chapter = max(1, target_total_words // chapter_count)
    effective_allow_template_fallback = (
        (
            bool(deterministic)
            and (Path(repo_root) / ".git").exists()
            and not is_recent_changes_scope
        )
        if allow_template_fallback is None
        else bool(allow_template_fallback)
    )
    outline = _build_outline(
        topic,
        chapter_count,
        sanitized_claims,
        sanitized_facts,
        source_text=source_text,
        parsed_sections=parsed_sections,
        allow_template_fallback=effective_allow_template_fallback,
    )
    for idx, ch in enumerate(outline):
        if idx < len(plan_chapters) and isinstance(plan_chapters[idx], Mapping):
            ch_target = plan_chapters[idx].get("target_words")
            if isinstance(ch_target, int) and not isinstance(ch_target, bool) and ch_target > 0:
                ch["target_words"] = ch_target
            else:
                ch["target_words"] = target_words_per_chapter
        else:
            ch["target_words"] = target_words_per_chapter

    # Stage 3 — Chapter Dialogue Generation
    caller = _make_llm_caller(client_fn, deterministic)
    auditor = ProseSlopAuditor()
    retired_metaphors: set[str] = set()
    used_llm = False
    live_s2_failures: list[str] = []
    chapter_sections: list[str] = []

    for ch in outline:
        ch_target_words = max(1, int(ch.get("target_words") or target_words_per_chapter))
        body = ""
        if caller is not None and not deterministic:
            body = _generate_chapter_llm(
                ch,
                host_a,
                host_b,
                ch_target_words,
                retired_metaphors,
                caller,
                hosts=host_list,
                host_personas=host_personas if eff_host_count == 2 else None,
            )
            if body:
                used_llm = True
            else:
                # Fail closed on live S2 failure: never silently substitute canned deterministic prose.
                live_s2_failures.append(f"chapter_{ch['index']}_live_s2_failed")
                continue
        elif deterministic:
            body = _generate_chapter_deterministic(
                ch,
                host_a,
                host_b,
                ch_target_words,
                host_list=host_list,
            )
        else:
            live_s2_failures.append(f"chapter_{ch['index']}_no_live_s2_caller")
            continue

        detected = auditor.detect_metaphor_families(body)
        if detected:
            retired_metaphors.update(detected)
        ch["metaphors_detected"] = sorted(detected)
        ch["word_count"] = _count_words(body)
        chapter_sections.append(f"## {ch['title']}\n\n{body}")

    live_s2_failed = len(live_s2_failures) > 0
    engine = f"openrouter:{OPENROUTER_MODEL}" if used_llm else "offline_deterministic"
    script = "\n\n".join(chapter_sections).strip() + "\n"

    # Stage 4 — Automatic S0 ProseSlopAuditor + Targeted Repair Loop
    # Always run deterministic egress/artifact scrubbing before any outbound LLM repair.
    script = _scrub_egress_for_repair(script)
    slop_audit = audit_prose_slop(script, strict_zero=True)
    repair_passes: list[dict[str, Any]] = []

    for pass_num in range(1, _MAX_REPAIR_PASSES + 1):
        if slop_audit.get("ok"):
            break
        before_script = script
        before_total = int(slop_audit.get("total_slop_findings", 0))
        llm_applied = False

        if caller is not None and slop_audit.get("findings"):
            repaired_llm = _attempt_llm_line_repair(
                script,
                slop_audit["findings"],
                caller,
                host_a,
                host_b,
                hosts=host_list,
            )
            if repaired_llm != script:
                script = _scrub_egress_for_repair(repaired_llm)
                llm_applied = True

        script = repair_slop_deterministic(script)
        post_det_audit = audit_prose_slop(script, strict_zero=True)
        metaphor_repaired = _repair_metaphor_repetition_lines(
            script,
            post_det_audit.get("findings") or [],
        )
        if metaphor_repaired != script:
            script = metaphor_repaired
            slop_audit = audit_prose_slop(script, strict_zero=True)
        else:
            slop_audit = post_det_audit
        after_total = int(slop_audit.get("total_slop_findings", 0))
        repair_passes.append(
            {
                "pass": pass_num,
                "llm_applied": llm_applied,
                "findings_before": before_total,
                "findings_after": after_total,
                "ok_after": bool(slop_audit.get("ok")),
            }
        )
        if script == before_script:
            break

    slop_failed = (
        int(slop_audit.get("contrast_not_x_its_y_count", 0)) > 0
        or int(slop_audit.get("sycophant_opener_count", 0)) > 0
        or slop_audit.get("ok") is not True
    )
    completeness_gate = _evaluate_script_completeness(
        script,
        hosts=host_list,
        min_minutes=min_minutes,
        wpm=wpm,
    )
    completeness_failed = completeness_gate.get("ok") is not True

    # Stage 4.5 — Fail-Closed Source Grounding Gate
    grounding_anchor_count = _count_grounding_anchors(source_text, outline=outline)
    calibrated_min_recall, grounding_calibration = _calibrate_min_anchor_recall(
        min_minutes=min_minutes,
        max_minutes=plan.get("max_minutes"),
        target_total_words=target_total_words,
        wpm=wpm,
        anchor_count=grounding_anchor_count,
    )
    source_grounding_gate = audit_source_grounding(
        script,
        source_text,
        outline=outline,
        min_anchor_recall=calibrated_min_recall,
    )
    source_grounding_gate["recall_calibration"] = grounding_calibration

    # Stage 5 — Hosted Jev 1.16.0 S1 Listenability + Grounding Check (fail-open on API errors)
    jev_listenability = _run_jev_listenability_check(
        script,
        topic,
        len(outline),
        deterministic=deterministic,
        jev_fn=jev_fn,
        source_text=source_text,
    )
    if (
        jev_listenability.get("status") == "ok"
        and jev_listenability.get("grounding_noul_value") is not None
    ):
        source_grounding_gate["jev_grounding_checked"] = True
        source_grounding_gate["jev_invents_unsupported_facts_or_timelines"] = (
            jev_listenability.get("grounding_noul_value")
        )
        if jev_listenability.get("grounding_flagged"):
            source_grounding_gate["ok"] = False
            g_val = jev_listenability.get("grounding_noul_value")
            source_grounding_gate["findings"].append(
                {
                    "kind": "jev_s1_ungrounded_facts_or_timelines",
                    "line_number": 1,
                    "chapter": "Overall",
                    "snippet": f"invents_unsupported_facts_or_timelines={g_val}",
                    "detail": (
                        f"Hosted Jev S1 flagged unsupported facts or timelines "
                        f"(invents_unsupported_facts_or_timelines={g_val})."
                    ),
                }
            )
            source_grounding_gate["reasons"].append(
                f"jev_s1_ungrounded_facts_or_timelines: {g_val}"
            )

    source_grounding_failed = source_grounding_gate.get("ok") is not True

    # Stage 6 — Artifacts, Pre-Render DeliverableQAReceiptV1 Gate, Multi-Voice Render & Receipts
    script_path = out / "script.md"
    episode_plan_path = out / "episode_plan.json"
    slop_audit_receipt_path = out / "slop_audit_receipt.json"
    production_receipt_path = out / "production_receipt.json"
    podcast_receipt_path = out / "podcast_receipt.json"
    deliverable_qa_pre_render_receipt_path = out / "deliverable_qa_pre_render_receipt.json"
    deliverable_qa_receipt_path = out / "deliverable_qa_receipt.json"
    # Invalidate any stale final approval from a previous run in a reused out_dir
    deliverable_qa_receipt_path.unlink(missing_ok=True)

    script_path.write_text(script, encoding="utf-8")
    if source_text.strip():
        (out / "source_briefing.md").write_text(source_text, encoding="utf-8")

    # Enforce dyadic act closure metadata from script turns (2-host mode only)
    parsed_turns_for_closure: list[dict[str, str]] = []
    for raw_ln in script.splitlines():
        m_sp = _SPEAKER_LINE_RE.match(raw_ln.strip())
        if m_sp:
            parsed_turns_for_closure.append({"speaker": m_sp.group(1).strip(), "text": m_sp.group(2).strip()})
    if eff_host_count == 2:
        _, dyadic_turn_sequence = enforce_dyadic_act_closure(
            parsed_turns_for_closure,
            host_a=host_a,
            host_b=host_b,
        )
    else:
        dyadic_turn_sequence = []

    episode_plan_payload = {
        "plan": plan,
        "outline": outline,
        "retired_metaphors": sorted(retired_metaphors),
        "anchored_claims": [a.to_dict() for a in anchors],
        "dossier": dossier.to_dict(),
        "dyadic_showrunner": host_personas,
    }
    episode_plan_path.write_text(
        json.dumps(episode_plan_payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    slop_receipt_payload = {
        "audit": slop_audit,
        "repair_passes": repair_passes,
        "source_grounding_gate": source_grounding_gate,
    }
    slop_audit_receipt_path.write_text(
        json.dumps(slop_receipt_payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    # REV-79 #1: Hard-wire verify_deliverable_qa (DeliverableQAReceiptV1) FAIL-CLOSED BEFORE audio synthesis
    script_sha256 = hashlib.sha256(script_path.read_bytes()).hexdigest()
    pre_render_qa_receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=out,
        source_text=source_text if source_text.strip() else None,
        attested_sha256=script_sha256,
        reviewer="deliverable_qa_pre_render",
        author="longform_podcast_portal",
        deterministic_only=bool(deterministic or jev_fn is None),
        pre_render=True,
    )
    write_deliverable_qa_receipt(pre_render_qa_receipt, deliverable_qa_pre_render_receipt_path)
    pre_render_qa_ok, pre_render_qa_errors = validate_deliverable_qa_receipt(
        pre_render_qa_receipt,
        expected_content_sha256=script_sha256,
        expected_kind="podcast_episode",
        expected_phase="pre_render",
    )
    pre_render_qa_failed = not pre_render_qa_ok

    # REV-79 #2: Multi-voice host separation pre-render check (prevents single-voice 'af_heart' leak)
    distinct_configured_voices = list(dict.fromkeys(voice_list))
    speaker_voice_map: dict[str, str] = {
        h: voice_list[i % len(voice_list)]
        for i, h in enumerate(host_list)
    }
    required_distinct_voices = 1 if eff_host_count == 1 else min(2, eff_host_count)
    multivoice_precheck_failed = len(distinct_configured_voices) < required_distinct_voices

    render_receipt: dict[str, Any] | None = None
    voice_counts: dict[str, int] = {}
    distinct_active_voices: int = len(distinct_configured_voices)
    error: str | None = None

    if live_s2_failed:
        ok = False
        error = f"live_s2_generation_failed_closed: {', '.join(live_s2_failures)}"
    elif slop_failed:
        ok = False
        reasons = ", ".join(str(r) for r in (slop_audit.get("reasons") or [])) or "slop_audit_failed"
        error = f"slop_audit_failed_closed: {reasons}"
    elif source_grounding_failed:
        ok = False
        reasons = (
            ", ".join(str(r) for r in (source_grounding_gate.get("reasons") or []))
            or "source_grounding_failed"
        )
        error = f"source_grounding_failed_closed: {reasons}"
    elif pre_render_qa_failed:
        ok = False
        error = f"deliverable_qa_pre_render_failed_closed: {', '.join(pre_render_qa_errors)}"
    elif completeness_failed:
        ok = False
        reasons = (
            ", ".join(str(r) for r in (completeness_gate.get("reasons") or []))
            or "completeness_gate_failed"
        )
        error = f"completeness_failed_closed: {reasons}"
    elif render and multivoice_precheck_failed:
        ok = False
        error = (
            f"multivoice_host_separation_failed_closed: distinct_configured_voices="
            f"{len(distinct_configured_voices)} < 2 ({voice_list})"
        )
    elif render:
        try:
            render_kwargs: dict[str, Any] = {
                "min_minutes": min_minutes,
                "voices": voice_list,
                "wpm": wpm,
                "speed": speed,
                "workers": workers,
            }
            if render_fn is None:
                render_receipt = dict(
                    _invoke_render_episode(
                        script_path,
                        out,
                        **render_kwargs,
                        tts_provider=tts_provider,
                        qa_receipt=pre_render_qa_receipt,
                        source_text=source_text if source_text.strip() else None,
                    )
                )
            else:
                fn_params = inspect.signature(render_fn).parameters
                accepts_qa_receipt = "qa_receipt" in fn_params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in fn_params.values()
                )
                if accepts_qa_receipt:
                    render_kwargs["qa_receipt"] = pre_render_qa_receipt
                render_receipt = dict(render_fn(script_path, out, **render_kwargs))
            # Verify multi-voice separation in emitted render_receipt
            raw_vc = (
                render_receipt.get("voice_counts")
                or (render_receipt.get("verification") or {}).get("voice_counts")
                or (render_receipt.get("manifest") or {}).get("voice_counts")
            )
            if isinstance(raw_vc, Mapping):
                voice_counts = {str(k): int(v) for k, v in raw_vc.items() if int(v) > 0}
                distinct_active_voices = len(voice_counts)
            raw_svm = (
                render_receipt.get("speaker_voice_map")
                or (render_receipt.get("cue_sheet") or {}).get("speaker_voice_map")
            )
            if isinstance(raw_svm, Mapping):
                speaker_voice_map = {str(k): str(v) for k, v in raw_svm.items()}

            ok = bool(render_receipt.get("ok"))
            if eff_host_count >= 2 and voice_counts and len(voice_counts) < 2:
                ok = False
                error = (
                    f"multivoice_collapse_detected: single_voice_counts={voice_counts} "
                    f"(expected >= 2 distinct host voices)"
                )
            elif not ok:
                render_reasons = (
                    render_receipt.get("reasons")
                    or (render_receipt.get("verification") or {}).get("reasons")
                    or render_receipt.get("error")
                )
                error = f"render_failed_closed: {render_reasons}"
        except Exception as exc:
            render_receipt = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            ok = False
            error = f"render_exception: {type(exc).__name__}: {exc}"
    else:
        ok = (
            bool(slop_audit.get("ok"))
            and bool(source_grounding_gate.get("ok"))
            and not pre_render_qa_failed
        )

    final_qa_receipt_path_str = (
        str(deliverable_qa_receipt_path)
        if (render and ok and deliverable_qa_receipt_path.is_file())
        else None
    )
    final_qa_receipt_dict = (
        render_receipt.get("deliverable_qa_receipt")
        if (
            render
            and ok
            and isinstance(render_receipt, Mapping)
            and isinstance(render_receipt.get("deliverable_qa_receipt"), Mapping)
        )
        else None
    )
    if render and ok:
        final_ok, final_errs = validate_deliverable_qa_receipt(
            final_qa_receipt_dict,
            expected_content_sha256=script_sha256,
            expected_kind="podcast_episode",
            expected_phase="final",
        )
        if not final_qa_receipt_path_str or not final_ok:
            ok = False
            deliverable_qa_receipt_path.unlink(missing_ok=True)
            final_qa_receipt_path_str = None
            error = f"deliverable_qa_final_failed_closed: {', '.join(final_errs or ['MISSING_FINAL_QA_RECEIPT'])}"

    showrunner_mode = "SOLO" if eff_host_count == 1 else ("ACTIVE" if eff_host_count == 2 else "PANEL")
    podcast_receipt_payload: dict[str, Any] = {
        "schema_version": "PodcastReceiptV1",
        "ok": ok,
        "topic": topic,
        "hosts": host_list,
        "host_count": eff_host_count,
        "expected_hosts": eff_host_count,
        "solo_mode": eff_host_count == 1,
        "voices": voice_list,
        "speaker_voice_map": speaker_voice_map,
        "voice_counts": voice_counts,
        "distinct_active_voices": distinct_active_voices,
        "multivoice_verified": distinct_active_voices >= 2,
        "distinct_hosts_verified": distinct_active_voices >= eff_host_count,
        "dyadic_showrunner": {
            "mode": showrunner_mode,
            "a1_host": host_a,
            "a2_host": host_b if eff_host_count >= 2 else None,
            "a1_pole_code": host_personas.get("a1_pole_code"),
            "a2_pole_code": host_personas.get("a2_pole_code"),
            "final_responder": dyadic_turn_sequence[-1] if dyadic_turn_sequence else ("a_1" if eff_host_count == 1 else "a_2"),
            "turn_count": len(dyadic_turn_sequence) if eff_host_count == 2 else len(parsed_turns_for_closure),
        },
        "deliverable_qa_pre_render_receipt_path": str(deliverable_qa_pre_render_receipt_path),
        "deliverable_qa_receipt_path": final_qa_receipt_path_str,
        "deliverable_qa_pre_render_ok": not pre_render_qa_failed,
        "deliverable_qa_pre_render_errors": pre_render_qa_errors,
        "rendered": render_receipt is not None,
    }
    if error is not None:
        podcast_receipt_payload["error"] = error
    podcast_receipt_path.write_text(
        json.dumps(podcast_receipt_payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    receipt: dict[str, Any] = {
        "ok": ok,
        "topic": topic,
        "out_dir": str(out),
        "script_path": str(script_path),
        "episode_plan_path": str(episode_plan_path),
        "slop_audit_receipt_path": str(slop_audit_receipt_path),
        "production_receipt_path": str(production_receipt_path),
        "podcast_receipt_path": str(podcast_receipt_path),
        "deliverable_qa_pre_render_receipt_path": str(deliverable_qa_pre_render_receipt_path),
        "deliverable_qa_pre_render_receipt": pre_render_qa_receipt.to_dict(),
        "deliverable_qa_receipt_path": final_qa_receipt_path_str,
        "deliverable_qa_receipt": final_qa_receipt_dict or pre_render_qa_receipt.to_dict(),
        "deliverable_qa_pre_render_ok": pre_render_qa_ok,
        "deliverable_qa_pre_render_errors": pre_render_qa_errors,
        "chapters": len(outline),
        "word_count": _count_words(script),
        "target_total_words": target_total_words,
        "min_minutes": int(min_minutes),
        "max_minutes": plan.get("max_minutes"),
        "wpm": int(wpm),
        "host_count": eff_host_count,
        "hosts": host_list,
        "solo_mode": eff_host_count == 1,
        "distinct_hosts_verified": distinct_active_voices >= eff_host_count,
        "tone": tone,
        "technical_level": technical_level,
        "scope": scope,
        "tts_provider": tts_provider,
        "style_notes": style_notes,
        "voices": voice_list,
        "speaker_voice_map": speaker_voice_map,
        "voice_counts": voice_counts,
        "distinct_active_voices": distinct_active_voices,
        "dyadic_showrunner": host_personas,
        "workers": int(workers),
        "rendered": render_receipt is not None,
        "deterministic": bool(deterministic),
        "engine": engine,
        "retired_metaphors": sorted(retired_metaphors),
        "claims_anchored_count": len(anchors),
        "slop_audit": slop_audit,
        "source_grounding_gate": source_grounding_gate,
        "completeness_gate": completeness_gate,
        "repair_passes": repair_passes,
        "jev_listenability": jev_listenability,
        "render_receipt": render_receipt,
    }
    if error is not None:
        receipt["error"] = error

    production_receipt_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return receipt
