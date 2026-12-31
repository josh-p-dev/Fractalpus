"""SmartScripts Media & Humanizer Briefing Packs (``media/*``).

Pure Python 3.10+ stdlib + in-repo helpers only. Deterministic ``s0_deterministic``
pack handlers for voice memos, weekly digests, PR explainers, architecture tours,
blameless incident postmortems, and zero-slop release announcements.
"""

# cli-only-intentional: reason=smartscript media pack library invoked via CLI; live seam wiring tracked separately expiry=2027-06-30

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.humanizer.investigative_engine import (
        scrub_egress_text as _repo_scrub_egress_text,
    )
except ImportError:  # pragma: no cover - defensive fallback
    _repo_scrub_egress_text = None

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - defensive fallback

    def windows_silent_subprocess_kwargs(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}


CATEGORY = "media"
COST_TIER = "s0_deterministic"

_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_openai", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")),
    ("secret_github", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}\b")),
    ("secret_aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("secret_bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}\b")),
    ("path_win_user", re.compile(r"[A-Za-z]:\\Users\\[^\s\"'`,;)]+")),
    ("path_win_user_fwd", re.compile(r"[A-Za-z]:/Users/[^\s\"'`,;)]+")),
    ("path_unix_user", re.compile(r"/(?:Users|home)/[^\s\"'`,;)]+")),
)

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_SHA_RE = re.compile(r"\b(?=[0-9a-fA-F]{7,40}\b)(?=.*\d)[0-9a-fA-F]{7,40}\b")
_LONG_FLAG_RE = re.compile(r"(?<!\w)--[A-Za-z0-9][A-Za-z0-9_-]*(?:=[^\s,.;)]+)?")
_SHORT_FLAG_RE = re.compile(r"(?<!\w)-[A-Za-z]\b")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s\"'`,;)]+")
_REL_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\"'`]))(?:\.{1,2}/|[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+(?:\.[A-Za-z0-9]{1,8})?"
)
_FILE_EXT_RE = re.compile(
    r"\b[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|json|yaml|yml|toml|md|sh|ps1|txt|log|rs|go|sql|cfg|ini)\b",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")

_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".ops",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}

_CONFIG_FILENAMES = {
    "pyproject.toml",
    "package.json",
    "tsconfig.json",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "fractalpus.config.json",
    "ruff.toml",
    ".ruff.toml",
    "pytest.ini",
    "setup.cfg",
}

_INTERNAL_JARGON_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bL[0-3]\b"), "team lead"),
    (re.compile(r"\bs0_deterministic\b", re.IGNORECASE), "deterministic"),
    (re.compile(r"\bTDD_THEATER\b"), "mock-only testing"),
    (re.compile(r"\bMAST-tagged\b", re.IGNORECASE), "categorized"),
    (re.compile(r"\bPCP\b"), "session handoff"),
)


def scrub_text(text: str) -> str:
    """Scrub secrets, tokens, and local user paths from any egress text."""
    cleaned = str(text or "")
    if _repo_scrub_egress_text is not None:
        cleaned = _repo_scrub_egress_text(cleaned)
    for label, pattern in _EXTRA_SECRET_PATTERNS:
        replacement = "<REDACTED_USER_PATH>" if "path" in label else "<REDACTED_SECRET>"
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _scrub_obj(value: Any) -> Any:
    """Recursively scrub strings inside JSON-serializable structures."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, list):
        return [_scrub_obj(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _scrub_obj(v) for k, v in value.items()}
    return value


def sanitize_spoken_text(text: str) -> str:
    """Strip SHAs, URLs, CLI flags, raw paths, backticks, and markdown noise for TTS."""
    cleaned = scrub_text(text)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _WIN_PATH_RE.sub("", cleaned)
    cleaned = _REL_PATH_RE.sub("", cleaned)
    cleaned = _FILE_EXT_RE.sub("", cleaned)
    cleaned = _LONG_FLAG_RE.sub("", cleaned)
    cleaned = _SHORT_FLAG_RE.sub("", cleaned)
    cleaned = _SHA_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"[#*_>~|]+", " ", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_spoken_clean(text: str) -> bool:
    """Verify that spoken output contains no URLs, commit SHAs, CLI flags, paths, or backticks."""
    if "`" in text:
        return False
    for pat in (_URL_RE, _SHA_RE, _LONG_FLAG_RE, _WIN_PATH_RE, _REL_PATH_RE, _FILE_EXT_RE):
        if pat.search(text):
            return False
    return True


def _run_git(repo_root: Path, args: list[str], *, timeout: int = 60) -> tuple[bool, str]:
    """Run a git command safely without spawning a Windows console window."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return False, ""


def _recent_commits(repo_root: Path, *, limit: int = 12, since_days: int | None = None) -> list[dict[str, str]]:
    """Collect recent git commits as structured dicts."""
    cmd = ["log", f"-n{max(1, int(limit))}", "--pretty=format:%H%x1f%ad%x1f%s", "--date=short"]
    if since_days is not None:
        cmd.append(f"--since={max(1, int(since_days))}.days.ago")
    ok, out = _run_git(repo_root, cmd)
    if not ok or not out:
        return []
    commits: list[dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            commits.append({"sha": parts[0].strip(), "date": parts[1].strip(), "subject": parts[2].strip()})
    return commits


def _probe_podcast_available() -> bool:
    """Softly probe whether ``fractalpus.podcast`` is importable without touching it."""
    try:
        return importlib.util.find_spec("fractalpus.podcast") is not None
    except (ImportError, ValueError):
        return False


def _build_envelope(
    *,
    ok: bool,
    pack_id: str,
    repo_root: Path,
    summary: str,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
    markdown: str,
    start_ts: float,
) -> dict[str, Any]:
    elapsed_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
    return {
        "ok": bool(ok),
        "pack_id": pack_id,
        "category": CATEGORY,
        "cost_tier": COST_TIER,
        "repo_root": scrub_text(str(repo_root.resolve())),
        "summary": scrub_text(summary),
        "findings": _scrub_obj(findings),
        "metrics": _scrub_obj(metrics),
        "markdown": scrub_text(markdown),
        "elapsed_ms": elapsed_ms,
    }


_MERGED_PR_RE = re.compile(r"#(\d{1,7})\b")


def _utc_compact_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _synthesize_audio_clip(
    *,
    chapter_id: str,
    title: str,
    spoken_script: str,
    out_dir: Path,
    tts_provider: str = "auto",
    speed: float = 1.0,
) -> dict[str, Any]:
    """Synthesize a single spoken clip via the TTS provider router (fail-closed)."""
    receipt: dict[str, Any] = {
        "audio_requested": True,
        "audio_ok": False,
        "audio_path": None,
        "audio_bytes": 0,
        "audio_duration_seconds": 0.0,
        "audio_provider_id": None,
        "audio_routing_receipt": None,
        "audio_error": None,
    }
    if not str(spoken_script or "").strip():
        receipt["audio_error"] = "empty_spoken_script"
        return receipt

    try:
        from fractalpus.podcast.tts_providers.router import synthesize_with_router
    except ImportError as exc:
        receipt["audio_error"] = f"tts_router_unavailable:{type(exc).__name__}"
        return receipt

    cues: dict[str, Any] = {
        "chapters": [
            {
                "id": chapter_id,
                "title": title,
                "segments": [{"speaker": "Narrator", "text": spoken_script}],
            }
        ]
    }
    try:
        manifest, routing = synthesize_with_router(
            cues,
            out_dir,
            voice_map={"Narrator": "default"},
            preference=tts_provider,
            speed=speed,
        )
    except Exception as exc:  # noqa: BLE001
        receipt["audio_error"] = f"synthesis_error:{type(exc).__name__}:{exc}"
        return receipt

    routing_summary = {
        "preference": routing.get("preference"),
        "selected_provider": routing.get("selected_provider"),
        "selected_kind": routing.get("selected_kind"),
        "cost_tier": routing.get("cost_tier"),
        "reason": routing.get("reason"),
    }
    receipt["audio_routing_receipt"] = routing_summary
    receipt["audio_provider_id"] = manifest.get("provider_id") or routing.get("selected_provider")
    receipt["audio_duration_seconds"] = float(manifest.get("actual_duration_seconds") or 0.0)

    wav_file: Path | None = None
    chapters = manifest.get("chapters")
    if isinstance(chapters, list):
        for ch in chapters:
            if not isinstance(ch, dict):
                continue
            raw_path = ch.get("wav_path")
            if not raw_path:
                continue
            cand = Path(str(raw_path))
            if cand.is_file() and cand.stat().st_size > 44:
                wav_file = cand
                break

    if bool(manifest.get("ok")) and wav_file is not None:
        receipt["audio_ok"] = True
        receipt["audio_path"] = scrub_text(str(wav_file))
        receipt["audio_bytes"] = int(wav_file.stat().st_size)
    else:
        receipt["audio_error"] = str(manifest.get("error") or "audio_artifact_missing_or_empty")
    return receipt


def _disabled_audio_receipt() -> dict[str, Any]:
    return {
        "audio_requested": False,
        "audio_ok": False,
        "audio_path": None,
        "audio_bytes": 0,
        "audio_duration_seconds": 0.0,
        "audio_provider_id": None,
        "audio_routing_receipt": None,
        "audio_error": None,
    }


def _extract_merged_pr_numbers(commits: list[dict[str, str]]) -> list[str]:
    seen: set[str] = set()
    prs: list[str] = []
    for commit in commits:
        for match in _MERGED_PR_RE.findall(str(commit.get("subject") or "")):
            ref = f"#{match}"
            if ref not in seen:
                seen.add(ref)
                prs.append(ref)
    return prs


def _read_pending_blockers(repo_root: Path) -> list[str]:
    inbox_path = repo_root / ".ops" / "btw_inbox.jsonl"
    if not inbox_path.is_file():
        return []
    items: list[str] = []
    try:
        raw_lines = inbox_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "").strip().lower()
        priority = str(row.get("priority") or "").strip().lower()
        needs_reply = bool(row.get("needs_reply"))
        is_pending = status in {"", "pending", "open", "needs_reply"}
        is_blocker = needs_reply or priority in {"high", "urgent", "blocker"}
        if not (is_pending and is_blocker):
            continue
        text = str(row.get("note") or row.get("summary") or row.get("text") or row.get("message") or "").strip()
        if text:
            items.append(scrub_text(text))
    return items


# ---------------------------------------------------------------------------
# 1. media-voice-memo
# ---------------------------------------------------------------------------


def run_media_voice_memo(
    repo_root: str | Path = ".",
    *,
    topic: str | None = None,
    commit_limit: int = 12,
    target_wpm: int = 150,
    synthesize_audio: bool = False,
    audio_out_dir: str | Path | None = None,
    tts_provider: str = "auto",
    speed: float = 1.0,
) -> dict[str, Any]:
    """Generate a crisp 45-90 second executive voice-memo script grounded in git history."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    wpm = max(80, int(target_wpm))
    commits = _recent_commits(root, limit=max(1, int(commit_limit)))
    clean_topic = sanitize_spoken_text(topic) if topic else "recent engineering progress"
    if not clean_topic:
        clean_topic = "recent engineering progress"

    cleaned_entries: list[tuple[str, str]] = []
    for c in commits:
        subj = sanitize_spoken_text(c["subject"])
        date = str(c.get("date") or "").strip()
        if subj:
            cleaned_entries.append((date, subj))

    shown_entries = cleaned_entries[:8]
    cleaned_subjects = [subj for _, subj in shown_entries]

    paragraphs: list[str] = [
        (
            f"Here is your executive voice memo on {clean_topic}. "
            "This short briefing covers the actual changes recorded in the repository, "
            "what landed, and what needs attention next, in plain spoken language with no raw log noise."
        ),
    ]

    if shown_entries:
        total_n = len(cleaned_entries)
        plural = "commit" if total_n == 1 else "commits"
        intro = f"There {'is' if total_n == 1 else 'are'} {total_n} recent {plural} in this snapshot."
        if total_n > len(shown_entries):
            intro += f" Here are the {len(shown_entries)} most recent updates with dates."
        else:
            intro += " Here is what landed, with dates."
        commit_lines = [
            f"On {date}, update {idx}: {subj}." if date else f"Update {idx}: {subj}."
            for idx, (date, subj) in enumerate(shown_entries, start=1)
        ]
        paragraphs.append(intro + " " + " ".join(commit_lines))

        dates = sorted({d for d, _ in cleaned_entries if d})
        if dates:
            span = (
                f"from {dates[0]} through {dates[-1]}"
                if dates[0] != dates[-1]
                else f"on {dates[0]}"
            )
            day_plural = "day" if len(dates) == 1 else "days"
            paragraphs.append(
                f"Across that window, activity runs {span}, covering {total_n} recorded {plural} "
                f"across {len(dates)} active {day_plural}. "
                "Keeping updates tied to concrete dates and outcomes makes it straightforward "
                "to verify what changed without digging back through diffs or terminal history."
            )
    else:
        paragraphs.append(
            f"There are no recent git commits visible in this snapshot, so this briefing centers directly on {clean_topic}. "
            "Verify the current baseline state, align on the single highest-leverage deliverable, "
            "and confirm the next testable increment before making broader changes."
        )

    paragraphs.append(
        f"For the next working session, focus on verifying that each of these recent changes behaves cleanly "
        f"under real inputs and that related checks stay green. "
        f"Close open follow-ups tied to {clean_topic} while context is fresh, "
        f"and flag any blocker before starting the next batch of changes. "
        f"That completes this voice memo on {clean_topic}."
    )

    spoken_script = sanitize_spoken_text("\n\n".join(paragraphs))
    word_count = len(spoken_script.split())
    est_seconds = round((word_count / wpm) * 60.0, 1)
    est_minutes = round(est_seconds / 60.0, 2)
    spoken_ok = is_spoken_clean(spoken_script)
    podcast_available = _probe_podcast_available()

    if synthesize_audio:
        target_dir = (
            Path(audio_out_dir)
            if audio_out_dir is not None
            else root / ".ops" / "podcasts" / f"memo-{_utc_compact_stamp()}"
        )
        audio_receipt = _synthesize_audio_clip(
            chapter_id="memo",
            title=clean_topic,
            spoken_script=spoken_script,
            out_dir=target_dir,
            tts_provider=tts_provider,
            speed=speed,
        )
    else:
        audio_receipt = _disabled_audio_receipt()

    ok = True if not synthesize_audio else bool(audio_receipt["audio_ok"])

    findings = [
        {
            "kind": "voice_memo_script",
            "topic": clean_topic,
            "commit_highlights": cleaned_subjects,
            "spoken_clean_verified": spoken_ok,
        }
    ]
    metrics: dict[str, Any] = {
        "word_count": word_count,
        "estimated_duration_seconds": est_seconds,
        "estimated_duration_minutes": est_minutes,
        "target_wpm": wpm,
        "commit_count": len(commits),
        "spoken_clean_verified": spoken_ok,
        "podcast_available": podcast_available,
        **audio_receipt,
    }
    audio_line = (
        f"- **Audio Artifact:** {audio_receipt['audio_path']} ({audio_receipt['audio_bytes']} bytes, "
        f"{audio_receipt['audio_duration_seconds']}s via {audio_receipt['audio_provider_id']})\n"
        if audio_receipt["audio_ok"]
        else (
            f"- **Audio Error:** {audio_receipt['audio_error']}\n"
            if synthesize_audio
            else ""
        )
    )
    markdown = (
        f"# Voice Memo Briefing: {clean_topic}\n\n"
        f"- **Estimated Duration:** {est_minutes} min ({est_seconds}s at {wpm} WPM)\n"
        f"- **Commits Grounded:** {len(commits)}\n"
        f"- **Spoken Clean:** {spoken_ok}\n"
        f"{audio_line}\n"
        f"## Spoken Script\n\n{spoken_script}\n"
    )
    summary = (
        f"Generated a {est_seconds}s spoken-clean voice memo ({word_count} words) "
        f"covering {len(commits)} commits on '{clean_topic}'."
    )
    return _build_envelope(
        ok=ok,
        pack_id="media-voice-memo",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 1b. Commute digest & briefing helpers
# ---------------------------------------------------------------------------


def build_commute_digest(
    repo_root: str | Path = ".",
    *,
    topic: str | None = None,
    commit_limit: int = 10,
    days: int = 2,
    target_wpm: int = 150,
    blockers: list[str] | None = None,
    merged_prs: list[str] | None = None,
) -> dict[str, Any]:
    """Build a crisp spoken-clean commute digest from real git commits, PR refs, and blockers."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    window_days = max(1, int(days))
    wpm = max(80, int(target_wpm))
    commits = _recent_commits(root, limit=max(1, int(commit_limit)), since_days=window_days)
    clean_topic = sanitize_spoken_text(topic) if topic else "commute engineering digest"
    if not clean_topic:
        clean_topic = "commute engineering digest"

    resolved_prs = (
        [scrub_text(str(p)).strip() for p in merged_prs if str(p).strip()]
        if merged_prs is not None
        else _extract_merged_pr_numbers(commits)
    )
    resolved_blockers = (
        [scrub_text(str(b)).strip() for b in blockers if str(b).strip()]
        if blockers is not None
        else _read_pending_blockers(root)
    )

    commit_highlights: list[str] = []
    commit_sentences: list[str] = []
    for c in commits[:8]:
        subj = sanitize_spoken_text(c["subject"])
        date = str(c.get("date") or "").strip()
        if subj:
            commit_highlights.append(subj)
            commit_sentences.append(f"On {date}, {subj}." if date else f"{subj}.")

    paragraphs: list[str] = [
        (
            f"Here is your {clean_topic} covering the last {window_days} "
            f"{'day' if window_days == 1 else 'days'}."
        )
    ]

    if commit_sentences:
        paragraphs.append(
            f"There {'is' if len(commits) == 1 else 'are'} {len(commits)} recorded "
            f"{'commit' if len(commits) == 1 else 'commits'}. "
            + " ".join(commit_sentences)
        )
    else:
        paragraphs.append(
            f"No new git commits were recorded in the last {window_days} "
            f"{'day' if window_days == 1 else 'days'}."
        )

    if resolved_prs:
        spoken_prs = ", ".join(sanitize_spoken_text(p) for p in resolved_prs[:8] if sanitize_spoken_text(p))
        paragraphs.append(
            f"Referenced pull requests in this window: {len(resolved_prs)}, including {spoken_prs}."
        )
    else:
        paragraphs.append("No pull request numbers were referenced in recent commit subjects.")

    if resolved_blockers:
        blocker_lines = " ".join(
            sanitize_spoken_text(b) for b in resolved_blockers[:5] if sanitize_spoken_text(b)
        )
        paragraphs.append(
            f"There {'is' if len(resolved_blockers) == 1 else 'are'} {len(resolved_blockers)} "
            f"open {'blocker' if len(resolved_blockers) == 1 else 'blockers'} waiting for attention. "
            f"{blocker_lines}"
        )
    else:
        paragraphs.append("No open blockers were reported in this snapshot.")

    spoken_script = sanitize_spoken_text("\n\n".join(paragraphs))
    word_count = len(spoken_script.split())
    est_seconds = round((word_count / wpm) * 60.0, 1)
    spoken_ok = is_spoken_clean(spoken_script)

    findings = [
        {
            "kind": "commute_digest",
            "topic": clean_topic,
            "commit_highlights": commit_highlights,
            "merged_prs": resolved_prs,
            "blockers": resolved_blockers,
            "spoken_clean_verified": spoken_ok,
        }
    ]
    metrics = {
        "word_count": word_count,
        "estimated_duration_seconds": est_seconds,
        "target_wpm": wpm,
        "days": window_days,
        "commit_count": len(commits),
        "merged_pr_count": len(resolved_prs),
        "blocker_count": len(resolved_blockers),
        "spoken_clean_verified": spoken_ok,
    }
    markdown = (
        f"# Commute Digest: {clean_topic}\n\n"
        f"- **Window:** Last {window_days} day(s)\n"
        f"- **Commits:** {len(commits)} | **PR Refs:** {len(resolved_prs)} | **Blockers:** {len(resolved_blockers)}\n"
        f"- **Estimated Duration:** {est_seconds}s ({word_count} words at {wpm} WPM)\n"
        f"- **Spoken Clean:** {spoken_ok}\n\n"
        f"## Spoken Script\n\n{spoken_script}\n"
    )
    summary = (
        f"Built commute digest ({est_seconds}s, {word_count} words): "
        f"{len(commits)} commit(s), {len(resolved_prs)} PR ref(s), {len(resolved_blockers)} blocker(s)."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-commute-digest",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


def run_commute_briefing(
    repo_root: str | Path = ".",
    *,
    topic: str | None = None,
    commit_limit: int = 10,
    days: int = 2,
    target_wpm: int = 150,
    synthesize_audio: bool = True,
    audio_out_dir: str | Path | None = None,
    tts_provider: str = "auto",
    speed: float = 1.0,
) -> dict[str, Any]:
    """Build a commute digest and optionally synthesize real audio via the TTS router."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    digest = build_commute_digest(
        root,
        topic=topic,
        commit_limit=commit_limit,
        days=days,
        target_wpm=target_wpm,
    )
    spoken_script = (
        digest["markdown"].split("## Spoken Script", 1)[1].strip()
        if "## Spoken Script" in digest["markdown"]
        else digest["summary"]
    )
    clean_topic = (
        str(digest["findings"][0].get("topic") or "commute engineering digest")
        if digest["findings"]
        else "commute engineering digest"
    )

    if synthesize_audio:
        target_dir = (
            Path(audio_out_dir)
            if audio_out_dir is not None
            else root / ".ops" / "podcasts" / f"commute-{_utc_compact_stamp()}"
        )
        audio_receipt = _synthesize_audio_clip(
            chapter_id="commute",
            title=clean_topic,
            spoken_script=spoken_script,
            out_dir=target_dir,
            tts_provider=tts_provider,
            speed=speed,
        )
    else:
        audio_receipt = _disabled_audio_receipt()

    ok = True if not synthesize_audio else bool(audio_receipt["audio_ok"])
    metrics = {**digest["metrics"], **audio_receipt}
    return _build_envelope(
        ok=ok,
        pack_id="media-commute-briefing",
        repo_root=root,
        summary=digest["summary"],
        findings=digest["findings"],
        metrics=metrics,
        markdown=digest["markdown"],
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 2. media-weekly-digest
# ---------------------------------------------------------------------------


def run_media_weekly_digest(
    repo_root: str | Path = ".",
    *,
    days: int = 7,
) -> dict[str, Any]:
    """Scan recent commits and release tags for a weekly digest + 2-host dialogue seed."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    window_days = max(1, int(days))
    commits = _recent_commits(root, limit=100, since_days=window_days)

    ok_tags, tags_out = _run_git(root, ["tag", "--sort=-creatordate"])
    tags = [t.strip() for t in tags_out.splitlines() if t.strip()][:10] if ok_tags else []

    highlights = [sanitize_spoken_text(c["subject"]) for c in commits[:10] if sanitize_spoken_text(c["subject"])]
    top_highlight = highlights[0] if highlights else "steady maintenance and baseline stability"

    dialogue_turns: list[dict[str, str]] = [
        {
            "speaker": "Maya",
            "line": sanitize_spoken_text(
                f"Welcome back to the weekly engineering digest. Over the last {window_days} days, "
                f"we recorded {len(commits)} commits and {len(tags)} release tags."
            ),
        },
        {
            "speaker": "Leo",
            "line": sanitize_spoken_text(
                f"The standout thread this week was {top_highlight}. "
                "It shows the team keeping changes focused and verifiable."
            ),
        },
        {
            "speaker": "Maya",
            "line": sanitize_spoken_text(
                "For anyone catching up quickly, the digest below breaks down the exact highlights "
                "and release milestones without any raw commit noise."
            ),
        },
        {
            "speaker": "Leo",
            "line": sanitize_spoken_text(
                "And heading into next week, the priority is verifying every new behavior end to end "
                "while keeping the release pipeline green."
            ),
        },
    ]

    digest_bullets = "\n".join(f"- {h}" for h in highlights) if highlights else "- No commits recorded in this window."
    tag_bullets = "\n".join(f"- {scrub_text(t)}" for t in tags[:5]) if tags else "- No release tags found."
    dialogue_md = "\n".join(f"**{turn['speaker']}:** {turn['line']}" for turn in dialogue_turns)

    markdown = (
        f"# Weekly Engineering Digest (Last {window_days} Days)\n\n"
        f"## Highlights ({len(commits)} commits, {len(tags)} tags)\n\n"
        f"{digest_bullets}\n\n"
        f"## Release Tags\n\n{tag_bullets}\n\n"
        f"## Two-Host Dialogue Seed (Maya & Leo)\n\n{dialogue_md}\n"
    )
    findings = [
        {"kind": "weekly_highlights", "highlights": highlights, "tags": tags[:5]},
        {"kind": "dialogue_seed", "hosts": ["Maya", "Leo"], "turns": dialogue_turns},
    ]
    metrics = {
        "days": window_days,
        "commit_count": len(commits),
        "tag_count": len(tags),
        "dialogue_turns": len(dialogue_turns),
    }
    summary = (
        f"Compiled {window_days}-day weekly digest with {len(commits)} commits, "
        f"{len(tags)} tags, and a {len(dialogue_turns)}-turn Maya & Leo dialogue seed."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-weekly-digest",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 3. media-pr-explainer
# ---------------------------------------------------------------------------


def _parse_unified_diff(diff_text: str) -> tuple[list[str], int, int]:
    files: list[str] = []
    seen: set[str] = set()
    insertions = 0
    deletions = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].strip()
            if path and path not in seen:
                seen.add(path)
                files.append(path)
        elif line.startswith("+") and not line.startswith("+++"):
            insertions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    return files, insertions, deletions


def run_media_pr_explainer(
    repo_root: str | Path = ".",
    *,
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    diff_text: str | None = None,
) -> dict[str, Any]:
    """Analyze a git diff or explicit diff_text into a plain-English PR walkthrough."""
    start_ts = time.perf_counter()
    root = Path(repo_root)

    raw_diff = diff_text
    diff_source = "explicit_diff_text"
    if raw_diff is None:
        ok, out = _run_git(root, ["diff", f"{base_ref}..{head_ref}"])
        if ok and out:
            raw_diff = out
            diff_source = f"{base_ref}..{head_ref}"
        else:
            ok_fb, out_fb = _run_git(root, ["diff", "HEAD~1..HEAD"])
            if ok_fb and out_fb:
                raw_diff = out_fb
                diff_source = "HEAD~1..HEAD"
            else:
                ok_show, out_show = _run_git(root, ["show", "--format=", "HEAD"])
                raw_diff = out_show if ok_show else ""
                diff_source = "HEAD"

    files, insertions, deletions = _parse_unified_diff(raw_diff or "")
    subsystems = sorted({f.split("/", 1)[0] if "/" in f else "(root)" for f in files})
    total_churn = insertions + deletions
    if total_churn >= 500 or len(subsystems) >= 4:
        risk_level = "high"
    elif total_churn >= 120 or len(subsystems) >= 2:
        risk_level = "medium"
    else:
        risk_level = "low"

    files_md = "\n".join(f"- `{scrub_text(f)}`" for f in files[:25]) if files else "- No changed files detected."
    subsystems_md = "\n".join(f"- `{scrub_text(s)}`" for s in subsystems) if subsystems else "- None"
    checklist = [
        "Run targeted unit tests covering each affected subsystem.",
        "Run linter/static checks on modified files.",
        "Verify no secrets, tokens, or machine-local paths appear in diffs or outputs.",
        "Confirm backward compatibility for existing callers and CLI flags.",
    ]
    checklist_md = "\n".join(f"- [ ] {item}" for item in checklist)

    markdown = (
        f"# PR Explainer ({scrub_text(diff_source)})\n\n"
        f"## What changed\n\n"
        f"This change touches **{len(files)}** file(s) with **+{insertions}** insertions and **-{deletions}** deletions.\n\n"
        f"{files_md}\n\n"
        f"## Affected subsystems\n\n{subsystems_md}\n\n"
        f"## Risk & blast radius\n\n"
        f"- **Risk level:** `{risk_level}`\n"
        f"- **Subsystem spread:** {len(subsystems)} subsystem(s)\n"
        f"- **Line churn:** {total_churn} total lines\n\n"
        f"## Verification checklist\n\n{checklist_md}\n"
    )
    findings = [
        {
            "kind": "pr_diff_summary",
            "diff_source": diff_source,
            "files": files[:25],
            "subsystems": subsystems,
            "risk_level": risk_level,
        }
    ]
    metrics = {
        "files_changed": len(files),
        "insertions": insertions,
        "deletions": deletions,
        "subsystem_count": len(subsystems),
        "risk_level": risk_level,
    }
    summary = (
        f"Explained PR diff ({diff_source}): {len(files)} file(s), +{insertions}/-{deletions} lines, "
        f"{len(subsystems)} subsystem(s), risk={risk_level}."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-pr-explainer",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 4. media-architecture-tour
# ---------------------------------------------------------------------------


def _extract_pyproject_scripts(pyproject_path: Path) -> list[str]:
    if not pyproject_path.is_file():
        return []
    text = pyproject_path.read_text(encoding="utf-8", errors="replace")
    scripts: list[str] = []
    in_scripts = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("["):
            in_scripts = line == "[project.scripts]"
            continue
        if in_scripts and "=" in line and not line.startswith("#"):
            name, target = line.split("=", 1)
            cleaned_target = target.strip().strip("\"'")
            scripts.append(f"{name.strip()} -> {cleaned_target}")
    return scripts


def _extract_package_json_scripts(pkg_path: Path) -> list[str]:
    if not pkg_path.is_file():
        return []
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    out: list[str] = []
    if isinstance(data, dict):
        for name, cmd in (data.get("scripts") or {}).items():
            out.append(f"npm:{name} -> {cmd}")
        bin_val = data.get("bin")
        if isinstance(bin_val, str):
            out.append(f"bin -> {bin_val}")
        elif isinstance(bin_val, dict):
            for name, target in bin_val.items():
                out.append(f"bin:{name} -> {target}")
    return out


def run_media_architecture_tour(
    repo_root: str | Path = ".",
    *,
    max_depth: int = 2,
) -> dict[str, Any]:
    """Inspect directory layout, entrypoints, CLI commands, and config files."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    depth_limit = max(1, int(max_depth))

    top_dirs: list[str] = []
    config_files: list[str] = []
    command_files: list[str] = []
    layout_lines: list[str] = []

    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name in _IGNORED_DIRS:
                continue
            if entry.is_dir():
                top_dirs.append(entry.name)
                layout_lines.append(f"- `{entry.name}/`")
                if depth_limit >= 2:
                    sub_dirs = [
                        sub.name
                        for sub in sorted(entry.iterdir(), key=lambda p: p.name.lower())
                        if sub.is_dir() and sub.name not in _IGNORED_DIRS
                    ][:8]
                    for sub in sub_dirs:
                        layout_lines.append(f"  - `{entry.name}/{sub}/`")
            elif entry.name in _CONFIG_FILENAMES:
                config_files.append(entry.name)

        # Find CLI / command modules up to depth_limit + 2
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            if any(part in _IGNORED_DIRS for part in rel.parts):
                continue
            if len(rel.parts) > depth_limit + 2:
                continue
            if "commands" in rel.parts or path.name in {"cli.py", "__main__.py"}:
                command_files.append(rel.as_posix())

    entrypoints = _extract_pyproject_scripts(root / "pyproject.toml") + _extract_package_json_scripts(
        root / "package.json"
    )

    layout_md = "\n".join(layout_lines[:40]) if layout_lines else "- (empty directory)"
    entry_md = "\n".join(f"- `{scrub_text(e)}`" for e in entrypoints[:20]) if entrypoints else "- None detected."
    config_md = "\n".join(f"- `{c}`" for c in sorted(config_files)) if config_files else "- None detected."
    cmd_md = "\n".join(f"- `{c}`" for c in command_files[:20]) if command_files else "- None detected."

    markdown = (
        f"# Codebase Architecture Tour\n\n"
        f"## Directory Layout (depth <= {depth_limit})\n\n{layout_md}\n\n"
        f"## Package Entrypoints\n\n{entry_md}\n\n"
        f"## CLI & Command Modules\n\n{cmd_md}\n\n"
        f"## Key Configuration Files\n\n{config_md}\n"
    )
    findings = [
        {
            "kind": "architecture_map",
            "top_level_dirs": top_dirs,
            "entrypoints": entrypoints[:20],
            "config_files": sorted(config_files),
            "command_files": command_files[:20],
        }
    ]
    metrics = {
        "top_level_dirs": len(top_dirs),
        "entrypoint_count": len(entrypoints),
        "config_files_found": len(config_files),
        "command_files_found": len(command_files),
    }
    summary = (
        f"Mapped architecture tour: {len(top_dirs)} top-level dirs, {len(entrypoints)} entrypoints, "
        f"{len(config_files)} config files, {len(command_files)} command modules."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-architecture-tour",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 5. media-incident-postmortem
# ---------------------------------------------------------------------------


def run_media_incident_postmortem(
    repo_root: str | Path = ".",
    *,
    log_text: str = "",
    incident_title: str | None = None,
    commit_limit: int = 8,
) -> dict[str, Any]:
    """Assemble a blameless, Honesty-Ladder-compliant incident postmortem."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    title = scrub_text(incident_title or "Operational Incident Postmortem")
    scrubbed_logs = scrub_text(log_text or "")
    commits = _recent_commits(root, limit=max(1, int(commit_limit)))

    log_lines = [ln.strip() for ln in scrubbed_logs.splitlines() if ln.strip()]
    error_lines = [
        ln
        for ln in log_lines
        if re.search(r"\b(ERROR|CRITICAL|FATAL|EXCEPTION|TRACEBACK|TIMEOUT|FAILED|5\d\d)\b", ln, re.IGNORECASE)
    ]

    confirmed_facts: list[str] = []
    if error_lines:
        confirmed_facts.append(f"Observed {len(error_lines)} error/failure log line(s) in provided incident logs.")
        for ln in error_lines[:5]:
            confirmed_facts.append(f"Log receipt: {ln}")
    elif log_lines:
        confirmed_facts.append(f"Received {len(log_lines)} log line(s) with no explicit ERROR/FATAL markers.")
    else:
        confirmed_facts.append("No raw log text was supplied; timeline relies solely on repository commit history.")

    if commits:
        confirmed_facts.append(
            f"Inspected {len(commits)} recent git commit(s); latest recorded commit date is {commits[0]['date']}."
        )

    hypotheses: list[str] = [
        (
            "Hypothesis (unverified): A recent configuration or dependency change may have triggered the observed errors; "
            "verify with an isolated reproduction test before treating as confirmed root cause."
        ),
        (
            "Hypothesis (unverified): Downstream timeout or rate-limit pressure may have amplified user-visible impact; "
            "verify against service telemetry."
        ),
    ]

    timeline_entries: list[str] = []
    for c in commits[:5]:
        timeline_entries.append(f"- `{c['date']}` — Repo commit: {scrub_text(c['subject'])}")
    for ln in error_lines[:5]:
        timeline_entries.append(f"- `log` — {ln}")
    if not timeline_entries:
        timeline_entries.append("- No timestamped commits or error log entries were available.")

    prevention_gates = [
        "Add a regression test reproducing the exact failure mode in CI.",
        "Enforce automated secret and path scrubbing on all diagnostic exports.",
        "Add a pre-deploy health check or circuit breaker to bound blast radius.",
    ]

    markdown = (
        f"# Blameless Incident Postmortem: {title}\n\n"
        "## Timeline\n\n" + "\n".join(timeline_entries) + "\n\n"
        "## Confirmed facts vs hypotheses\n\n"
        "### Confirmed facts (directly observed)\n\n"
        + "\n".join(f"- {f}" for f in confirmed_facts)
        + "\n\n### Hypotheses (require verification)\n\n"
        + "\n".join(f"- {h}" for h in hypotheses)
        + "\n\n## Root cause\n\n"
        + (
            "Preliminary indicator points to the error signatures captured above; "
            "final root cause remains open until a deterministic reproduction confirms the exact fault."
            if error_lines
            else "Root cause not yet established from the supplied evidence."
        )
        + "\n\n## Blast radius\n\n"
        + f"- Error log lines observed: {len(error_lines)}\n"
        + f"- Recent commits in inspection window: {len(commits)}\n\n"
        + "## Concrete prevention gates\n\n"
        + "\n".join(f"- [ ] {g}" for g in prevention_gates)
        + "\n"
    )

    findings = [
        {"kind": "confirmed_facts", "items": confirmed_facts},
        {"kind": "hypotheses", "items": hypotheses},
        {"kind": "prevention_gates", "items": prevention_gates},
    ]
    metrics = {
        "log_line_count": len(log_lines),
        "error_line_count": len(error_lines),
        "commit_count": len(commits),
        "confirmed_fact_count": len(confirmed_facts),
        "hypothesis_count": len(hypotheses),
    }
    summary = (
        f"Assembled blameless postmortem '{title}' with {len(confirmed_facts)} confirmed fact(s) "
        f"and {len(hypotheses)} hypothesis(es)."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-incident-postmortem",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 6. media-release-announcement
# ---------------------------------------------------------------------------


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    text = pyproject.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
    return m.group(1).strip() if m else None


def _read_latest_changelog_bullets(repo_root: Path) -> list[str]:
    changelog = repo_root / "CHANGELOG.md"
    if not changelog.is_file():
        return []
    text = changelog.read_text(encoding="utf-8", errors="replace")
    bullets: list[str] = []
    seen_heading = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            if seen_heading and bullets:
                break
            seen_heading = True
            continue
        if line.startswith(("- ", "* ")):
            bullets.append(line[2:].strip())
    return bullets[:10]


def _dejargon(text: str) -> str:
    cleaned = scrub_text(text)
    for pat, repl in _INTERNAL_JARGON_REPLACEMENTS:
        cleaned = pat.sub(repl, cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def run_media_release_announcement(
    repo_root: str | Path = ".",
    *,
    version: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Read CHANGELOG.md + pyproject.toml version (or explicit inputs) for crisp release notes."""
    start_ts = time.perf_counter()
    root = Path(repo_root)
    resolved_version = scrub_text(version or _read_pyproject_version(root) or "unreleased")

    raw_bullets: list[str] = []
    if notes:
        for line in notes.splitlines():
            stripped = line.strip().lstrip("-* ").strip()
            if stripped:
                raw_bullets.append(stripped)
    else:
        raw_bullets = _read_latest_changelog_bullets(root)

    if not raw_bullets:
        commits = _recent_commits(root, limit=6)
        raw_bullets = [c["subject"] for c in commits]

    clean_bullets = [_dejargon(b) for b in raw_bullets if _dejargon(b)]
    if not clean_bullets:
        clean_bullets = ["Maintenance update with stability and reliability improvements."]

    social_bullets = [
        f"Release {resolved_version} is live: {clean_bullets[0]}",
        *[f"Also included: {b}" for b in clean_bullets[1:4]],
    ]

    notes_md = "\n".join(f"- {b}" for b in clean_bullets)
    social_md = "\n".join(f"- {b}" for b in social_bullets)

    markdown = (
        f"# Release Announcement: {resolved_version}\n\n"
        f"## Release Notes\n\n{notes_md}\n\n"
        f"## Social & Thread Bullets\n\n{social_md}\n"
    )
    findings = [
        {
            "kind": "release_announcement",
            "version": resolved_version,
            "release_notes": clean_bullets,
            "social_bullets": social_bullets,
        }
    ]
    metrics = {
        "version": resolved_version,
        "highlight_count": len(clean_bullets),
        "social_bullet_count": len(social_bullets),
    }
    summary = (
        f"Prepared release announcement for {resolved_version} with "
        f"{len(clean_bullets)} release note(s) and {len(social_bullets)} social bullet(s)."
    )
    return _build_envelope(
        ok=True,
        pack_id="media-release-announcement",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown=markdown,
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# Registry, Dispatcher, and CLI
# ---------------------------------------------------------------------------

PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "media-voice-memo": run_media_voice_memo,
    "media-weekly-digest": run_media_weekly_digest,
    "media-pr-explainer": run_media_pr_explainer,
    "media-architecture-tour": run_media_architecture_tour,
    "media-incident-postmortem": run_media_incident_postmortem,
    "media-release-announcement": run_media_release_announcement,
}


def run_pack(pack_id: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch a ``media/*`` SmartScript pack by id."""
    handler = PACK_HANDLERS.get(pack_id)
    if handler is None:
        available = ", ".join(sorted(PACK_HANDLERS))
        raise KeyError(f"Unknown media pack '{pack_id}'. Available: {available}")
    return handler(**kwargs)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media_packs",
        description="Run deterministic SmartScripts Humanizer & Media Briefing packs (media/*).",
    )
    parser.add_argument("--list", action="store_true", help="List available media packs.")
    parser.add_argument("--pack", dest="pack_opt", default=None, help="Pack id to run.")
    parser.add_argument("command", nargs="?", default=None, help="Optional subcommand ('run').")
    parser.add_argument("pack_pos", nargs="?", default=None, help="Pack id when using 'run <pack_id>'.")
    parser.add_argument("--repo-root", default=".", help="Target repository root.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--topic", default=None, help="Topic for media-voice-memo.")
    parser.add_argument("--commit-limit", type=int, default=12, help="Commit limit.")
    parser.add_argument("--target-wpm", type=int, default=150, help="Target WPM for voice memo.")
    parser.add_argument(
        "--synthesize-audio",
        action="store_true",
        help="Synthesize real WAV audio via the TTS provider router.",
    )
    parser.add_argument("--audio-out-dir", default=None, help="Output directory for synthesized audio.")
    parser.add_argument("--tts-provider", default="auto", help="TTS provider preference (auto, os_native, etc.).")
    parser.add_argument("--days", type=int, default=7, help="Lookback days for media-weekly-digest.")
    parser.add_argument("--base-ref", default="origin/main", help="Base ref for media-pr-explainer.")
    parser.add_argument("--head-ref", default="HEAD", help="Head ref for media-pr-explainer.")
    parser.add_argument("--diff-text", default=None, help="Explicit diff text for media-pr-explainer.")
    parser.add_argument("--max-depth", type=int, default=2, help="Max depth for media-architecture-tour.")
    parser.add_argument("--log-text", default="", help="Log text for media-incident-postmortem.")
    parser.add_argument("--incident-title", default=None, help="Incident title for media-incident-postmortem.")
    parser.add_argument("--version", default=None, help="Explicit version for media-release-announcement.")
    parser.add_argument("--notes", default=None, help="Explicit notes for media-release-announcement.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``fractalpus.smartscripts.library.media_packs``."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list:
        packs = sorted(PACK_HANDLERS)
        if args.as_json:
            print(json.dumps({"packs": packs}, indent=2))
        else:
            for pid in packs:
                print(pid)
        return 0

    pack_id = args.pack_opt
    if not pack_id:
        if args.command == "run":
            pack_id = args.pack_pos
        elif args.command in PACK_HANDLERS:
            pack_id = args.command

    if not pack_id or pack_id not in PACK_HANDLERS:
        parser.print_usage()
        return 2

    kwargs: dict[str, Any] = {"repo_root": args.repo_root}
    if pack_id == "media-voice-memo":
        kwargs.update(
            {
                "topic": args.topic,
                "commit_limit": args.commit_limit,
                "target_wpm": args.target_wpm,
                "synthesize_audio": args.synthesize_audio,
                "audio_out_dir": args.audio_out_dir,
                "tts_provider": args.tts_provider,
            }
        )
    elif pack_id == "media-weekly-digest":
        kwargs.update({"days": args.days})
    elif pack_id == "media-pr-explainer":
        kwargs.update({"base_ref": args.base_ref, "head_ref": args.head_ref, "diff_text": args.diff_text})
    elif pack_id == "media-architecture-tour":
        kwargs.update({"max_depth": args.max_depth})
    elif pack_id == "media-incident-postmortem":
        kwargs.update(
            {
                "log_text": args.log_text,
                "incident_title": args.incident_title,
                "commit_limit": args.commit_limit,
            }
        )
    elif pack_id == "media-release-announcement":
        kwargs.update({"version": args.version, "notes": args.notes})

    result = run_pack(pack_id, **kwargs)
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(result["markdown"])
    return 0 if result.get("ok") else 1


__all__ = [
    "CATEGORY",
    "COST_TIER",
    "PACK_HANDLERS",
    "build_commute_digest",
    "is_spoken_clean",
    "main",
    "run_commute_briefing",
    "run_media_architecture_tour",
    "run_media_incident_postmortem",
    "run_media_pr_explainer",
    "run_media_release_announcement",
    "run_media_voice_memo",
    "run_media_weekly_digest",
    "run_pack",
    "sanitize_spoken_text",
    "scrub_text",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
