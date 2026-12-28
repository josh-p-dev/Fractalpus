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

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import inspect
import json
from pathlib import Path
import re
from typing import Any

from fractalpus.humanizer.anti_slop_prose_gate import (
    ProseSlopAuditor,
    audit_prose_slop,
    audit_source_grounding,
    repair_slop_deterministic,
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

__all__ = ["produce_longform_podcast"]

_DEFAULT_HOSTS: tuple[str, str] = ("Maya", "Leo")
_DEFAULT_VOICES: tuple[str, str] = ("af_heart", "am_michael")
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


def _normalize_hosts(hosts: Sequence[str]) -> tuple[str, str]:
    cleaned: list[str] = []
    for h in hosts:
        name = re.sub(r"[^A-Za-z0-9 _-]", "", str(h or "")).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    if len(cleaned) >= 2:
        return cleaned[0], cleaned[1]
    if len(cleaned) == 1:
        fallback = _DEFAULT_HOSTS[1] if cleaned[0] != _DEFAULT_HOSTS[1] else _DEFAULT_HOSTS[0]
        return cleaned[0], fallback
    return _DEFAULT_HOSTS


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
        if stripped.startswith("```") or stripped.startswith("~~~"):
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
        if stripped.startswith("```") or stripped.startswith("~~~"):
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
    host_b: str,
    retired_metaphors: set[str],
    *,
    has_source_briefing: bool = False,
) -> str:
    retired_text = ", ".join(sorted(retired_metaphors)) if retired_metaphors else "none yet"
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
    return (
        f"You are writing a sharp, natural, dry-witted technical podcast dialogue between "
        f"{host_a} and {host_b} in the style of Dwarkesh, Acquired, and oxide and friends.\n"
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
        f"- Format every spoken turn strictly as `**{host_a}:** ...` or `**{host_b}:** ...`.\n"
        f"- Alternate turns with roughly balanced 50/50 speaking time.\n"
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
    host_b: str,
    target_words: int,
) -> str:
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
        host_a_frames = (
            "Looking directly at {title}: {point}.",
            "The verified briefing for {title} notes that {point}.",
            "One concrete detail in {title} stands out: {point}.",
            "On the evidence side for {title}, {point}.",
        )
        host_b_frames = (
            "That matters for {title} because {point}.",
            "Pushing on that detail in {title}: {point}.",
            "Keeping the numbers exact for {title}, {point}.",
            "The practical takeaway in {title} is clear: {point}.",
        )
        while words < min_words:
            speaker = host_a if turn % 2 == 0 else host_b
            frames = host_a_frames if turn % 2 == 0 else host_b_frames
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

    while words < min_words:
        speaker = host_a if turn % 2 == 0 else host_b
        templates = _DETERMINISTIC_HOST_A_ANGLES if turn % 2 == 0 else _DETERMINISTIC_HOST_B_ANGLES
        tmpl_idx = (idx * 3 + turn) % len(templates)
        current_claim = claims[turn % len(claims)] if claims else claim_phrase
        sentence = templates[tmpl_idx].format(
            topic=safe_topic,
            beat=beat,
            question=question,
            claim_phrase=current_claim,
        )
        # Add a second concrete sentence on alternating turns for natural pacing.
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
) -> str:
    source_section = str(chapter.get("source_section") or "").strip()
    source_briefing = str(chapter.get("source_briefing") or "").strip()
    has_source_briefing = bool(source_section or source_briefing)
    sys_prompt = _build_chapter_system_prompt(
        host_a,
        host_b,
        retired_metaphors,
        has_source_briefing=has_source_briefing,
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
            f"\n=== CHAPTER SOURCE MATERIAL (STRICT CLOSED-WORLD GROUNDING) ===\n{source_section[:8000]}"
        )
    if source_briefing:
        prompt_parts.append(
            f"\n=== FULL EPISODE SOURCE BRIEFING (CONTEXT ONLY — DO NOT INVENT FACTS OUTSIDE THIS) ===\n{source_briefing[:8000]}"
        )
    prompt_parts.append(
        f"\nTarget length: approximately {target_words} words.\n"
        f"Start immediately with **{host_a}:** or **{host_b}:**."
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
                    f"using **{host_a}:** and **{host_b}:** turns. Stay strictly closed-world "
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

    total_turns = sum(speaker_turns.values())
    reasons: list[str] = []
    if len(hosts) >= 2:
        if len(speaker_turns) < 2:
            reasons.append(
                f"single_host_script: distinct_hosts={len(speaker_turns)} < 2"
            )
        elif total_turns > 0:
            for speaker, count in speaker_turns.items():
                share = float(count) / float(total_turns)
                if share < 0.20:
                    reasons.append(
                        f"single_host_script: host '{speaker}' share={share:.2f} < 0.20"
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
    host_b: str,
) -> str:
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
                            f"Keep speaker prefixes (**{host_a}:** or **{host_b}:**). Remove contrast clichés, "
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


def _run_jev_listenability_check(
    script: str,
    topic: str,
    chapter_count: int,
    *,
    deterministic: bool,
    jev_fn: Callable[..., Any] | None,
    source_text: str = "",
) -> dict[str, Any]:
    has_source = bool((source_text or "").strip())
    source_excerpt = _scrub_source_briefing(source_text[:3500]) if has_source else ""

    if jev_fn is not None:
        try:
            meta: dict[str, Any] = {"topic": topic, "chapters": chapter_count}
            if has_source:
                meta["source_excerpt"] = source_excerpt
            raw = jev_fn(script, meta)
            result_obj = dict(raw) if isinstance(raw, Mapping) else raw
            g_val, g_flagged = _extract_jev_grounding_signal(result_obj)
            return {
                "status": "ok",
                "backend": "custom_jev_fn",
                "hosted_jev_invoked": True,
                "result": result_obj,
                "grounding_noul_value": g_val,
                "grounding_flagged": g_flagged,
            }
        except Exception as exc:
            return {
                "status": "error",
                "backend": "custom_jev_fn",
                "hosted_jev_invoked": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "grounding_noul_value": None,
                "grounding_flagged": False,
            }

    if deterministic:
        return {
            "status": "skipped",
            "backend": "offline_deterministic",
            "reason": "deterministic_mode",
            "hosted_jev_invoked": False,
            "grounding_noul_value": None,
            "grounding_flagged": False,
        }

    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

        excerpt = scrub_egress_text(script[:3500])
        state: dict[str, Any] = {
            "topic": scrub_egress_text(topic),
            "excerpt": excerpt,
            "chapters": chapter_count,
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
            state["source_excerpt"] = source_excerpt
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
        status = str(getattr(decision, "status", "error"))
        answered_model = getattr(decision, "answered_model", None)
        estimated_cost = getattr(decision, "estimated_cost_usd", None)
        skipped_reason = getattr(decision, "skipped_reason", None)
        answer = getattr(decision, "answer", None)
        g_val, g_flagged = _extract_jev_grounding_signal(answer)
        return {
            "status": status,
            "backend": "hosted_jev",
            "answered_model": answered_model,
            "estimated_cost_usd": estimated_cost,
            "reason": skipped_reason,
            "answer": answer,
            "hosted_jev_invoked": status == "ok",
            "grounding_noul_value": g_val,
            "grounding_flagged": g_flagged,
        }
    except Exception as exc:
        return {
            "status": "error",
            "backend": "hosted_jev",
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
    return render_episode(script_path, out_dir, **kwargs)


def produce_longform_podcast(
    *,
    topic: str,
    out_dir: Path | str,
    source_text: str = "",
    repo_root: Path | str = ".",
    min_minutes: int = 45,
    chapters: int | None = None,
    wpm: int = 148,
    hosts: Sequence[str] = ("Maya", "Leo"),
    voices: Sequence[str] = ("af_heart", "am_michael"),
    speed: float = 1.0,
    workers: int = 3,
    render: bool = True,
    deterministic: bool = False,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    jev_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Produce a long-form two-host technical podcast with zero-slop verification."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    host_a, host_b = _normalize_hosts(hosts)
    voice_list = [str(v).strip() for v in voices if str(v).strip()] or list(_DEFAULT_VOICES)

    # Stage 1 — Repo Investigation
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
        wpm=wpm,
        chapters=effective_chapters,
        buffer_minutes=5,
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
    outline = _build_outline(
        topic,
        chapter_count,
        sanitized_claims,
        sanitized_facts,
        source_text=source_text,
        parsed_sections=parsed_sections,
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
    chapter_sections: list[str] = []

    for ch in outline:
        ch_target_words = max(1, int(ch.get("target_words") or target_words_per_chapter))
        body = ""
        if caller is not None:
            body = _generate_chapter_llm(
                ch,
                host_a,
                host_b,
                ch_target_words,
                retired_metaphors,
                caller,
            )
            if body:
                used_llm = True
        if not body:
            body = _generate_chapter_deterministic(ch, host_a, host_b, ch_target_words)

        detected = auditor.detect_metaphor_families(body)
        if detected:
            retired_metaphors.update(detected)
        ch["metaphors_detected"] = sorted(detected)
        ch["word_count"] = _count_words(body)
        chapter_sections.append(f"## {ch['title']}\n\n{body}")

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
        hosts=hosts,
        min_minutes=min_minutes,
        wpm=wpm,
    )
    completeness_failed = completeness_gate.get("ok") is not True

    # Stage 4.5 — Fail-Closed Source Grounding Gate
    source_grounding_gate = audit_source_grounding(script, source_text, outline=outline)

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

    # Stage 6 — Artifacts, Render & Fail-Closed Receipt
    script_path = out / "script.md"
    episode_plan_path = out / "episode_plan.json"
    slop_audit_receipt_path = out / "slop_audit_receipt.json"
    production_receipt_path = out / "production_receipt.json"

    script_path.write_text(script, encoding="utf-8")
    episode_plan_payload = {
        "plan": plan,
        "outline": outline,
        "retired_metaphors": sorted(retired_metaphors),
        "anchored_claims": [a.to_dict() for a in anchors],
        "dossier": dossier.to_dict(),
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

    render_receipt: dict[str, Any] | None = None
    error: str | None = None
    if slop_failed:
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
    elif completeness_failed:
        ok = False
        reasons = (
            ", ".join(str(r) for r in (completeness_gate.get("reasons") or []))
            or "completeness_gate_failed"
        )
        error = f"completeness_failed_closed: {reasons}"
    elif render:
        try:
            render_receipt = _invoke_render_episode(
                script_path,
                out,
                min_minutes=min_minutes,
                voices=voice_list,
                wpm=wpm,
                speed=speed,
                workers=workers,
            )
            ok = bool(render_receipt.get("ok"))
            if not ok:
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
        ok = bool(slop_audit.get("ok")) and bool(source_grounding_gate.get("ok"))

    receipt: dict[str, Any] = {
        "ok": ok,
        "topic": topic,
        "out_dir": str(out),
        "script_path": str(script_path),
        "episode_plan_path": str(episode_plan_path),
        "slop_audit_receipt_path": str(slop_audit_receipt_path),
        "production_receipt_path": str(production_receipt_path),
        "chapters": len(outline),
        "word_count": _count_words(script),
        "target_total_words": target_total_words,
        "min_minutes": int(min_minutes),
        "wpm": int(wpm),
        "hosts": [host_a, host_b],
        "voices": voice_list,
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
