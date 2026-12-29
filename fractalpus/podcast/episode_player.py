"""Self-contained interactive HTML5 episode player generator for Fractalpus Podcast Studio.

Generates a single zero-CDN HTML file (``episode_player.html``) with:
- Inline CSS custom properties and dark/light theme toggle (``data-theme``).
- Inline ``<canvas>`` waveform scrubber derived from local WAV amplitude (stdlib ``wave``)
  or deterministic transcript-density bars for MP3/script-only episodes.
- Real HTML5 ``<audio>`` playback when ``audio_src`` is present, plus a graceful simulated
  timeline clock for script-only mode so every control works offline.
- Playback speed selector (1.0x, 1.25x, 1.5x, 1.75x, 2.0x).
- Clickable chapter markers (sidebar + timeline ticks) with extracted commit/PR/file badges.
- Full-text searchable transcript with color-coded speaker badges (1..4+ hosts),
  click-to-seek lines, active-line highlight, and keyboard shortcuts.
- Strict XSS hygiene: ``html.escape`` for HTML text, ``</`` -> ``<\\/`` for embedded JSON,
  and DOM creation via ``textContent`` (no unescaped ``innerHTML``).
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import re
import struct
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "extract_chapter_refs",
    "generate_episode_player",
    "render_episode_player_html",
]

_DEFAULT_WPM = 148
_WAVEFORM_BARS = 96

_CHAPTER_HEADING_RE = re.compile(r"^##\s+(.+)$")
_SPEAKER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\*\*\[([A-Za-z][A-Za-z0-9 _-]{0,31})\]\s*(?::\*\*|\*\*:)\s*(.+)$"),
    re.compile(r"^\*\*([A-Za-z][A-Za-z0-9 _-]{0,31})\s*(?::\*\*|\*\*:)\s*(.+)$"),
    re.compile(r"^\[([A-Za-z][A-Za-z0-9 _-]{0,31})\]:\s*(.+)$"),
    re.compile(r"^([A-Za-z][A-Za-z0-9_-]{0,24}):\s*(.+)$"),
)
_NON_SPEAKER_LABELS = frozenset(
    {
        "http",
        "https",
        "note",
        "notes",
        "warning",
        "tip",
        "summary",
        "chapter",
        "section",
        "source",
        "sources",
        "link",
        "links",
        "ref",
        "refs",
        "url",
        "title",
        "topic",
        "duration",
        "date",
        "episode",
    }
)

_PR_REF_RE = re.compile(r"\b(?:PR|pr)\s*#(\d+)\b")
_COMMIT_REF_RE = re.compile(
    r"(?=\b[0-9a-f]{7,40}\b)(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}"
)
_FILE_REF_RE = re.compile(
    r"\b([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|md|json|toml|ts|tsx|js|jsx|rs|blood|yaml|yml|html|css|sh))\b"
)
_SHOW_NOTES_TS_RE = re.compile(r"^\s*[-*]?\s*\[?(\d{1,2}):(\d{2})(?::(\d{2}))?\]?\s*[-–—:]?\s*(.+)$")

_SAFE_URL_SCHEMES = ("https://", "http://", "./", "../", "/")


def _escape_json_for_script(payload: Any) -> str:
    """Serialize payload as JSON safe for embedding inside a ``<script>`` tag."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_mmss(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _sanitize_href(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = str(url).strip()
    lowered = cleaned.lower()
    if lowered.startswith(_SAFE_URL_SCHEMES):
        return cleaned
    return None


def _estimate_duration_seconds(text: str, wpm: int = _DEFAULT_WPM) -> float:
    words = len(re.findall(r"\S+", text))
    if words == 0:
        return 2.0
    rate = max(60, int(wpm))
    return max(2.0, round((words / float(rate)) * 60.0, 2))


def extract_chapter_refs(
    text: str,
    *,
    repo_url: str | None = None,
) -> list[dict[str, str]]:
    """Extract PR, commit, and file path references from episode text."""
    base = (repo_url or "").strip().rstrip("/")
    if base and not _sanitize_href(base):
        base = ""

    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for m in _PR_REF_RE.finditer(text):
        num = m.group(1)
        label = f"PR #{num}"
        key = ("pr", label)
        if key in seen:
            continue
        seen.add(key)
        href = f"{base}/pull/{num}" if base else ""
        refs.append({"kind": "pr", "label": label, "href": href})

    for m in _COMMIT_REF_RE.finditer(text):
        sha = m.group(0)
        short = sha[:7]
        key = ("commit", short)
        if key in seen:
            continue
        seen.add(key)
        href = f"{base}/commit/{sha}" if base else ""
        refs.append({"kind": "commit", "label": short, "href": href})

    for m in _FILE_REF_RE.finditer(text):
        fpath = m.group(1)
        key = ("file", fpath)
        if key in seen:
            continue
        seen.add(key)
        href = f"{base}/blob/main/{fpath}" if base else ""
        refs.append({"kind": "file", "label": fpath, "href": href})

    return refs


def _compute_waveform_from_wav(wav_path: Path, bars: int = _WAVEFORM_BARS) -> list[float] | None:
    """Compute normalized RMS amplitude bars from a local PCM WAV file using stdlib ``wave``."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_frames = wf.getnframes()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            if n_frames <= 0 or n_channels <= 0 or sampwidth not in (1, 2, 4):
                return None
            # Sample up to ~200k frames across the file for fast deterministic envelope extraction.
            raw = wf.readframes(min(n_frames, 2_000_000))
    except (OSError, wave.Error, EOFError):
        return None

    frame_bytes = n_channels * sampwidth
    total_samples = len(raw) // frame_bytes
    if total_samples <= 0:
        return None

    if sampwidth == 2:
        fmt_char = "h"
        scale = 32768.0
    elif sampwidth == 1:
        fmt_char = "B"
        scale = 128.0
    else:
        fmt_char = "i"
        scale = 2147483648.0

    chunk = max(1, total_samples // bars)
    peaks: list[float] = []
    for i in range(bars):
        start_f = i * chunk
        if start_f >= total_samples:
            peaks.append(0.12)
            continue
        end_f = min(total_samples, start_f + chunk)
        step = max(1, (end_f - start_f) // 64)
        acc = 0.0
        count = 0
        for f_idx in range(start_f, end_f, step):
            offset = f_idx * frame_bytes
            try:
                val = struct.unpack_from(f"<{fmt_char}", raw, offset)[0]
            except struct.error:
                break
            norm = (val - 128.0) / scale if sampwidth == 1 else val / scale
            acc += norm * norm
            count += 1
        rms = math.sqrt(acc / count) if count else 0.0
        peaks.append(rms)

    max_peak = max(peaks) if peaks else 0.0
    if max_peak <= 1e-6:
        return None
    return [round(max(0.12, min(1.0, p / max_peak)), 3) for p in peaks]


def _compute_waveform_from_transcript(
    transcript: Sequence[Mapping[str, Any]],
    duration: float,
    seed_text: str,
    bars: int = _WAVEFORM_BARS,
) -> list[float]:
    """Generate deterministic waveform bars from transcript word density."""
    if bars <= 0:
        return []
    safe_dur = max(1.0, float(duration))
    buckets = [0.0] * bars
    for line in transcript:
        start = float(line.get("start_seconds") or 0.0)
        end = float(line.get("end_seconds") or (start + 2.0))
        text = str(line.get("text") or "")
        words = max(1, len(text.split()))
        b_start = max(0, min(bars - 1, int((start / safe_dur) * bars)))
        b_end = max(b_start, min(bars - 1, int((end / safe_dur) * bars)))
        span = max(1, b_end - b_start + 1)
        density = words / float(span)
        for idx in range(b_start, b_end + 1):
            buckets[idx] += density

    max_val = max(buckets) if buckets else 0.0
    digest = hashlib.sha256(seed_text.encode("utf-8", errors="ignore")).digest()
    out: list[float] = []
    for i in range(bars):
        base = (buckets[i] / max_val) if max_val > 0 else 0.45
        jitter = (digest[i % len(digest)] / 255.0) * 0.28
        level = max(0.14, min(0.98, 0.22 + base * 0.56 + jitter * 0.45))
        out.append(round(level, 3))
    return out


def _normalize_speaker_and_text(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "```")):
        return None
    for pat in _SPEAKER_PATTERNS:
        m = pat.match(stripped)
        if m:
            speaker = m.group(1).strip()
            text = m.group(2).strip()
            if speaker.lower() in _NON_SPEAKER_LABELS:
                return None
            if text:
                return speaker, text
    return None


def _parse_cuesheet(
    cuesheet: Mapping[str, Any],
    *,
    wpm: int = _DEFAULT_WPM,
    repo_url: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    """Parse chapters & transcript from a ``CueSheetV1`` mapping."""
    chapters: list[dict[str, Any]] = []
    transcript: list[dict[str, Any]] = []
    cursor = 0.0

    raw_chapters = cuesheet.get("chapters")
    if isinstance(raw_chapters, Sequence) and not isinstance(raw_chapters, (str, bytes)):
        for ch_idx, ch in enumerate(raw_chapters, start=1):
            if not isinstance(ch, Mapping):
                continue
            ch_title = str(ch.get("title") or ch.get("heading") or f"Chapter {ch_idx}")
            ch_start = float(ch["start_seconds"]) if ch.get("start_seconds") is not None else cursor
            ch_texts: list[str] = [ch_title]
            segs = ch.get("segments")
            if isinstance(segs, Sequence) and not isinstance(segs, (str, bytes)):
                for seg in segs:
                    if not isinstance(seg, Mapping):
                        continue
                    speaker = str(seg.get("speaker") or seg.get("voice") or "Host")
                    text = str(seg.get("text") or seg.get("spoken_text") or "").strip()
                    if not text:
                        continue
                    dur = (
                        float(seg["duration_seconds"])
                        if seg.get("duration_seconds") is not None
                        else _estimate_duration_seconds(text, wpm=wpm)
                    )
                    seg_start = float(seg["start_seconds"]) if seg.get("start_seconds") is not None else cursor
                    seg_end = round(seg_start + max(0.5, dur), 2)
                    transcript.append(
                        {
                            "speaker": speaker,
                            "text": text,
                            "start_seconds": round(seg_start, 2),
                            "end_seconds": seg_end,
                            "chapter_index": ch_idx - 1,
                        }
                    )
                    ch_texts.append(text)
                    cursor = max(cursor, seg_end)
            refs = extract_chapter_refs("\n".join(ch_texts), repo_url=repo_url)
            chapters.append(
                {
                    "title": ch_title,
                    "start_seconds": round(ch_start, 2),
                    "links": refs,
                }
            )
    else:
        raw_segs = cuesheet.get("segments")
        if isinstance(raw_segs, Sequence) and not isinstance(raw_segs, (str, bytes)):
            for seg in raw_segs:
                if not isinstance(seg, Mapping):
                    continue
                speaker = str(seg.get("speaker") or seg.get("voice") or "Host")
                text = str(seg.get("text") or seg.get("spoken_text") or "").strip()
                if not text:
                    continue
                dur = (
                    float(seg["duration_seconds"])
                    if seg.get("duration_seconds") is not None
                    else _estimate_duration_seconds(text, wpm=wpm)
                )
                seg_start = float(seg["start_seconds"]) if seg.get("start_seconds") is not None else cursor
                seg_end = round(seg_start + max(0.5, dur), 2)
                transcript.append(
                    {
                        "speaker": speaker,
                        "text": text,
                        "start_seconds": round(seg_start, 2),
                        "end_seconds": seg_end,
                        "chapter_index": 0,
                    }
                )
                cursor = max(cursor, seg_end)
            if transcript:
                joined = "\n".join(line["text"] for line in transcript)
                chapters.append(
                    {
                        "title": "Episode",
                        "start_seconds": 0.0,
                        "links": extract_chapter_refs(joined, repo_url=repo_url),
                    }
                )

    total = float(cuesheet["duration_seconds"]) if cuesheet.get("duration_seconds") else cursor
    return chapters, transcript, max(total, cursor)


def _parse_script_markdown(
    script_text: str,
    *,
    wpm: int = _DEFAULT_WPM,
    repo_url: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    """Parse chapters & speaker turns from a markdown script."""
    chapters: list[dict[str, Any]] = []
    transcript: list[dict[str, Any]] = []
    chapter_bufs: list[list[str]] = []
    cursor = 0.0
    in_fence = False

    for raw_line in script_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        ch_match = _CHAPTER_HEADING_RE.match(stripped)
        if ch_match:
            ch_title = ch_match.group(1).strip()
            chapters.append(
                {
                    "title": ch_title,
                    "start_seconds": round(cursor, 2),
                    "links": [],
                }
            )
            chapter_bufs.append([ch_title])
            continue

        parsed = _normalize_speaker_and_text(stripped)
        if parsed is None:
            continue
        speaker, text = parsed
        if not chapters:
            chapters.append({"title": "Episode", "start_seconds": 0.0, "links": []})
            chapter_bufs.append([])
        ch_idx = len(chapters) - 1
        dur = _estimate_duration_seconds(text, wpm=wpm)
        seg_start = round(cursor, 2)
        seg_end = round(cursor + dur, 2)
        transcript.append(
            {
                "speaker": speaker,
                "text": text,
                "start_seconds": seg_start,
                "end_seconds": seg_end,
                "chapter_index": ch_idx,
            }
        )
        chapter_bufs[ch_idx].append(text)
        cursor = seg_end

    for idx, ch in enumerate(chapters):
        ch["links"] = extract_chapter_refs("\n".join(chapter_bufs[idx]), repo_url=repo_url)

    return chapters, transcript, cursor


def _parse_show_notes(
    show_notes_text: str,
    *,
    repo_url: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Extract optional timestamped chapters and global refs from ``show_notes.md``."""
    chapters: list[dict[str, Any]] = []
    for raw_line in show_notes_text.splitlines():
        m = _SHOW_NOTES_TS_RE.match(raw_line)
        if not m:
            continue
        first = int(m.group(1))
        second = int(m.group(2))
        third = m.group(3)
        if third is not None:
            secs = first * 3600 + second * 60 + int(third)
        else:
            secs = first * 60 + second
        label = m.group(4).strip()
        if label:
            chapters.append(
                {
                    "title": label,
                    "start_seconds": float(secs),
                    "links": extract_chapter_refs(label, repo_url=repo_url),
                }
            )
    extra_refs = extract_chapter_refs(show_notes_text, repo_url=repo_url)
    return chapters, extra_refs


def _normalize_chapters(
    chapters: Sequence[Mapping[str, Any]],
    *,
    extra_chapter_links: Mapping[str, Any] | None = None,
    repo_url: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, ch in enumerate(chapters, start=1):
        title = str(ch.get("title") or f"Chapter {idx}")
        start = max(0.0, float(ch.get("start_seconds") or 0.0))
        links: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        raw_links = ch.get("links")
        if isinstance(raw_links, Sequence) and not isinstance(raw_links, (str, bytes)):
            for lnk in raw_links:
                if isinstance(lnk, Mapping):
                    label = str(lnk.get("label") or lnk.get("text") or "").strip()
                    href = _sanitize_href(str(lnk.get("href") or lnk.get("url") or "")) or ""
                    kind = str(lnk.get("kind") or "ref").strip()
                    if label and (kind, label) not in seen:
                        seen.add((kind, label))
                        links.append({"kind": kind, "label": label, "href": href})

        for auto_ref in extract_chapter_refs(title, repo_url=repo_url):
            key = (auto_ref["kind"], auto_ref["label"])
            if key not in seen:
                seen.add(key)
                links.append(auto_ref)

        if extra_chapter_links and title in extra_chapter_links:
            extra_list = extra_chapter_links[title]
            if isinstance(extra_list, Sequence) and not isinstance(extra_list, (str, bytes)):
                for item in extra_list:
                    if isinstance(item, Mapping):
                        label = str(item.get("label") or item.get("text") or "").strip()
                        href = _sanitize_href(str(item.get("href") or item.get("url") or "")) or ""
                        kind = str(item.get("kind") or "ref").strip()
                        if label and (kind, label) not in seen:
                            seen.add((kind, label))
                            links.append({"kind": kind, "label": label, "href": href})
                    elif isinstance(item, str):
                        for auto_ref in extract_chapter_refs(item, repo_url=repo_url):
                            key = (auto_ref["kind"], auto_ref["label"])
                            if key not in seen:
                                seen.add(key)
                                links.append(auto_ref)

        out.append({"title": title, "start_seconds": round(start, 2), "links": links})
    return out


def _normalize_transcript(
    transcript: Sequence[Mapping[str, Any]],
    *,
    wpm: int = _DEFAULT_WPM,
) -> tuple[list[dict[str, Any]], float]:
    out: list[dict[str, Any]] = []
    cursor = 0.0
    for line in transcript:
        speaker = str(line.get("speaker") or "Host").strip() or "Host"
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        start = float(line["start_seconds"]) if line.get("start_seconds") is not None else cursor
        if line.get("end_seconds") is not None:
            end = max(start + 0.5, float(line["end_seconds"]))
        else:
            end = start + _estimate_duration_seconds(text, wpm=wpm)
        out.append(
            {
                "speaker": speaker,
                "text": text,
                "start_seconds": round(start, 2),
                "end_seconds": round(end, 2),
                "chapter_index": int(line.get("chapter_index") or 0),
            }
        )
        cursor = max(cursor, end)
    return out, round(cursor, 2)


def render_episode_player_html(
    *,
    title: str = "Fractalpus Podcast Episode",
    audio_src: str | None = None,
    chapters: Sequence[Mapping[str, Any]] = (),
    transcript: Sequence[Mapping[str, Any]] = (),
    metadata: Mapping[str, Any] | None = None,
    duration_seconds: float | None = None,
) -> str:
    """Render a 100% self-contained, zero-CDN interactive HTML5 podcast player."""
    meta = dict(metadata) if metadata else {}
    repo_url = _sanitize_href(str(meta.get("repo_url") or "")) if meta.get("repo_url") else None
    extra_chapter_links = (
        meta.get("chapter_links") if isinstance(meta.get("chapter_links"), Mapping) else None
    )

    norm_transcript, inferred_duration = _normalize_transcript(transcript)
    norm_chapters = _normalize_chapters(
        chapters,
        extra_chapter_links=extra_chapter_links,
        repo_url=repo_url,
    )
    if not norm_chapters and norm_transcript:
        joined = "\n".join(line["text"] for line in norm_transcript)
        norm_chapters = [
            {
                "title": "Episode",
                "start_seconds": 0.0,
                "links": extract_chapter_refs(joined, repo_url=repo_url),
            }
        ]

    eff_duration = (
        max(1.0, float(duration_seconds))
        if duration_seconds is not None and float(duration_seconds) > 0
        else max(1.0, inferred_duration)
    )
    if norm_chapters:
        max_ch_start = max(float(c["start_seconds"]) for c in norm_chapters)
        eff_duration = max(eff_duration, max_ch_start + 1.0)

    raw_waveform = meta.get("waveform")
    if isinstance(raw_waveform, Sequence) and not isinstance(raw_waveform, (str, bytes)) and len(raw_waveform) >= 8:
        waveform = [round(max(0.1, min(1.0, float(x))), 3) for x in raw_waveform]
    else:
        waveform = _compute_waveform_from_transcript(
            norm_transcript,
            eff_duration,
            seed_text=title,
            bars=_WAVEFORM_BARS,
        )

    safe_audio_src = _sanitize_href(audio_src) if audio_src else None
    mode_label = "Audio Ready" if safe_audio_src else "Script-Only Mode (Simulated Clock)"

    speakers: list[str] = []
    for line in norm_transcript:
        if line["speaker"] not in speakers:
            speakers.append(line["speaker"])

    episode_payload = {
        "title": title,
        "audioSrc": safe_audio_src or "",
        "duration": round(eff_duration, 2),
        "waveform": waveform,
        "chapters": norm_chapters,
        "transcript": norm_transcript,
        "speakers": speakers,
        "tone": str(meta.get("tone") or ""),
        "hosts": list(meta.get("hosts") or speakers),
    }
    embedded_json = _escape_json_for_script(episode_payload)

    escaped_title = html.escape(title, quote=True)
    escaped_mode = html.escape(mode_label, quote=True)
    escaped_dur = html.escape(_format_mmss(eff_duration), quote=True)

    audio_tag = (
        f'<audio id="episode-audio" preload="metadata" src="{html.escape(safe_audio_src, quote=True)}"></audio>'
        if safe_audio_src
        else '<audio id="episode-audio" preload="none"></audio>'
    )

    subtitle_parts: list[str] = []
    if meta.get("tone"):
        subtitle_parts.append(str(meta["tone"]).replace("_", " ").title())
    if speakers:
        subtitle_parts.append(f"{len(speakers)} host{'s' if len(speakers) != 1 else ''}: {', '.join(speakers)}")
    subtitle_parts.append(mode_label)
    escaped_subtitle = html.escape(" · ".join(subtitle_parts), quote=True)

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escaped_title} — Fractalpus Podcast Studio</title>
<style>
  :root, [data-theme="dark"] {{
    --bg: #0c0f16;
    --surface: #141925;
    --surface-2: #1c2333;
    --border: #2a3347;
    --text: #eef2fa;
    --text-muted: #98a4bc;
    --accent: #6aa9ff;
    --accent-soft: rgba(106, 169, 255, 0.16);
    --wave-idle: #33415f;
    --wave-active: #6aa9ff;
    --host-0: #6aa9ff;
    --host-1: #5be0b5;
    --host-2: #f6b26b;
    --host-3: #d291ff;
    --badge-bg: #202a40;
    --shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
  }}
  [data-theme="light"] {{
    --bg: #f4f6fb;
    --surface: #ffffff;
    --surface-2: #eef2f9;
    --border: #d5dce8;
    --text: #161d2b;
    --text-muted: #526078;
    --accent: #2563eb;
    --accent-soft: rgba(37, 99, 235, 0.12);
    --wave-idle: #c1cce0;
    --wave-active: #2563eb;
    --host-0: #1d4ed8;
    --host-1: #047857;
    --host-2: #b45309;
    --host-3: #7e22ce;
    --badge-bg: #e7eef9;
    --shadow: 0 8px 24px rgba(15, 23, 42, 0.08);
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  .shell {{
    max-width: 1180px;
    margin: 0 auto;
    padding: 20px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 22px;
    box-shadow: var(--shadow);
  }}
  .eyebrow {{
    font-size: 12px;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--accent);
    font-weight: 700;
  }}
  h1 {{
    margin: 4px 0 6px;
    font-size: 22px;
    line-height: 1.25;
  }}
  .subtitle {{
    color: var(--text-muted);
    font-size: 13px;
  }}
  button, select {{
    font: inherit;
    color: var(--text);
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    cursor: pointer;
  }}
  .theme-btn {{
    padding: 7px 12px;
    font-size: 13px;
    white-space: nowrap;
  }}
  .player-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 22px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .wave-wrap {{
    position: relative;
    width: 100%;
    height: 76px;
    background: var(--surface-2);
    border-radius: 10px;
    overflow: hidden;
    border: 1px solid var(--border);
    cursor: pointer;
  }}
  canvas#waveform {{
    width: 100%;
    height: 100%;
    display: block;
  }}
  .chapter-ticks {{
    position: relative;
    height: 12px;
    margin-top: -8px;
  }}
  .chapter-tick {{
    position: absolute;
    top: 0;
    width: 3px;
    height: 10px;
    border-radius: 2px;
    background: var(--accent);
    transform: translateX(-50%);
    opacity: 0.85;
    cursor: pointer;
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }}
  .play-btn {{
    background: var(--accent);
    color: #fff;
    border: none;
    padding: 9px 18px;
    font-weight: 700;
    min-width: 88px;
  }}
  .skip-btn {{
    padding: 7px 10px;
    font-size: 13px;
  }}
  .time-readout {{
    font-variant-numeric: tabular-nums;
    font-size: 13px;
    color: var(--text-muted);
    margin-right: auto;
  }}
  .speed-group {{
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 13px;
    color: var(--text-muted);
  }}
  .speed-btn {{
    padding: 5px 9px;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }}
  .speed-btn.active {{
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }}
  .workspace {{
    display: grid;
    grid-template-columns: 320px 1fr;
    gap: 16px;
    align-items: start;
  }}
  @media (max-width: 860px) {{
    .workspace {{
      grid-template-columns: 1fr;
    }}
  }}
  .panel {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 16px;
    box-shadow: var(--shadow);
  }}
  .panel h2 {{
    margin: 0 0 12px;
    font-size: 14px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
  }}
  .chapter-list {{
    display: flex;
    flex-direction: column;
    gap: 8px;
    list-style: none;
    margin: 0;
    padding: 0;
  }}
  .chapter-item {{
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease;
  }}
  .chapter-item.active {{
    border-color: var(--accent);
    background: var(--accent-soft);
  }}
  .chapter-head {{
    display: flex;
    justify-content: space-between;
    gap: 8px;
    align-items: baseline;
    font-size: 14px;
    font-weight: 600;
  }}
  .chapter-ts {{
    font-variant-numeric: tabular-nums;
    font-size: 12px;
    color: var(--accent);
    flex-shrink: 0;
  }}
  .chapter-links {{
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    margin-top: 7px;
  }}
  .ref-badge {{
    display: inline-block;
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 999px;
    background: var(--badge-bg);
    color: var(--text);
    text-decoration: none;
    border: 1px solid var(--border);
  }}
  .ref-badge:hover {{
    border-color: var(--accent);
  }}
  .search-row {{
    display: flex;
    gap: 10px;
    align-items: center;
    margin-bottom: 12px;
  }}
  #transcript-search {{
    flex: 1;
    padding: 8px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    font: inherit;
    font-size: 14px;
  }}
  #match-count {{
    font-size: 12px;
    color: var(--text-muted);
    white-space: nowrap;
  }}
  .transcript-list {{
    display: flex;
    flex-direction: column;
    gap: 8px;
    max-height: 540px;
    overflow-y: auto;
    padding-right: 4px;
  }}
  .line-item {{
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 10px 12px;
    border-radius: 10px;
    border: 1px solid transparent;
    background: var(--surface-2);
    cursor: pointer;
  }}
  .line-item:hover {{
    border-color: var(--border);
  }}
  .line-item.active {{
    border-color: var(--accent);
    background: var(--accent-soft);
  }}
  .line-item.hidden {{
    display: none;
  }}
  .line-meta {{
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 12px;
  }}
  .speaker-badge {{
    font-weight: 700;
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 999px;
    color: #0b0e14;
  }}
  [data-theme="light"] .speaker-badge {{
    color: #fff;
  }}
  .line-ts {{
    font-variant-numeric: tabular-nums;
    color: var(--text-muted);
  }}
  .line-text {{
    font-size: 14px;
    margin: 0;
  }}
  .kbd-hint {{
    font-size: 12px;
    color: var(--text-muted);
  }}
  .empty-state {{
    font-size: 13px;
    color: var(--text-muted);
    padding: 10px 0;
  }}
</style>
</head>
<body>
<div class="shell">
  <header>
    <div>
      <div class="eyebrow">Fractalpus Podcast Studio · {escaped_mode}</div>
      <h1>{escaped_title}</h1>
      <div class="subtitle">{escaped_subtitle}</div>
    </div>
    <button type="button" id="theme-toggle" class="theme-btn" aria-label="Toggle dark or light theme">Light Theme</button>
  </header>

  <section class="player-card" aria-label="Audio Player">
    {audio_tag}
    <div class="wave-wrap" id="wave-wrap" title="Click or drag to seek">
      <canvas id="waveform" width="960" height="76"></canvas>
    </div>
    <div class="chapter-ticks" id="chapter-ticks"></div>
    <div class="controls">
      <button type="button" id="play-btn" class="play-btn">Play</button>
      <button type="button" id="back-btn" class="skip-btn" title="Seek back 5s">-5s</button>
      <button type="button" id="fwd-btn" class="skip-btn" title="Seek forward 5s">+5s</button>
      <div class="time-readout"><span id="time-now">00:00</span> / <span id="time-total">{escaped_dur}</span></div>
      <div class="speed-group" role="group" aria-label="Playback speed">
        <span>Speed:</span>
        <button type="button" class="speed-btn active" data-speed="1.0">1.0x</button>
        <button type="button" class="speed-btn" data-speed="1.25">1.25x</button>
        <button type="button" class="speed-btn" data-speed="1.5">1.5x</button>
        <button type="button" class="speed-btn" data-speed="1.75">1.75x</button>
        <button type="button" class="speed-btn" data-speed="2.0">2.0x</button>
      </div>
    </div>
    <div class="kbd-hint">Shortcuts: Space play/pause · Left/Right seek ±5s · / search transcript</div>
  </section>

  <div class="workspace">
    <aside class="panel" aria-label="Chapters">
      <h2>Chapters</h2>
      <ul class="chapter-list" id="chapter-list"></ul>
    </aside>

    <main class="panel" aria-label="Searchable Transcript">
      <h2>Transcript</h2>
      <div class="search-row">
        <input type="search" id="transcript-search" placeholder="Search transcript..." aria-label="Search transcript">
        <span id="match-count"></span>
      </div>
      <div class="transcript-list" id="transcript-list"></div>
    </main>
  </div>
</div>

<script type="application/json" id="episode-data">{embedded_json}</script>
<script>
(function () {{
  "use strict";
  const dataEl = document.getElementById("episode-data");
  const data = JSON.parse(dataEl.textContent || "{{}}");
  const audio = document.getElementById("episode-audio");
  const hasAudio = Boolean(data.audioSrc);
  const duration = Math.max(1, Number(data.duration || 60));
  const waveform = Array.isArray(data.waveform) && data.waveform.length ? data.waveform : [0.4];
  const chapters = Array.isArray(data.chapters) ? data.chapters : [];
  const transcript = Array.isArray(data.transcript) ? data.transcript : [];
  const speakers = Array.isArray(data.speakers) ? data.speakers : [];

  const playBtn = document.getElementById("play-btn");
  const backBtn = document.getElementById("back-btn");
  const fwdBtn = document.getElementById("fwd-btn");
  const timeNowEl = document.getElementById("time-now");
  const timeTotalEl = document.getElementById("time-total");
  const waveWrap = document.getElementById("wave-wrap");
  const canvas = document.getElementById("waveform");
  const ticksEl = document.getElementById("chapter-ticks");
  const chapterListEl = document.getElementById("chapter-list");
  const transcriptListEl = document.getElementById("transcript-list");
  const searchInput = document.getElementById("transcript-search");
  const matchCountEl = document.getElementById("match-count");
  const themeBtn = document.getElementById("theme-toggle");

  let currentTime = 0;
  let playing = false;
  let playbackRate = 1.0;
  let simTimer = null;
  let lastTickMs = 0;
  let dragging = false;

  function formatTime(sec) {{
    const total = Math.max(0, Math.round(sec));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(s).padStart(2, "0");
    return h > 0 ? h + ":" + mm + ":" + ss : mm + ":" + ss;
  }}

  function speakerColor(name) {{
    const idx = Math.max(0, speakers.indexOf(name)) % 4;
    const styles = getComputedStyle(document.documentElement);
    return styles.getPropertyValue("--host-" + idx).trim() || "#6aa9ff";
  }}

  function getEffectiveDuration() {{
    if (hasAudio && Number.isFinite(audio.duration) && audio.duration > 0) {{
      return audio.duration;
    }}
    return duration;
  }}

  function applyTheme(theme) {{
    const next = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    themeBtn.textContent = next === "dark" ? "Light Theme" : "Dark Theme";
    try {{
      localStorage.setItem("fractalpus_player_theme", next);
    }} catch (_e) {{}}
    drawWaveform();
    refreshSpeakerColors();
  }}

  try {{
    const saved = localStorage.getItem("fractalpus_player_theme");
    if (saved === "light" || saved === "dark") {{
      applyTheme(saved);
    }}
  }} catch (_e) {{}}

  themeBtn.addEventListener("click", function () {{
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(cur === "dark" ? "light" : "dark");
  }});

  function drawWaveform() {{
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    const styles = getComputedStyle(document.documentElement);
    const idleColor = styles.getPropertyValue("--wave-idle").trim() || "#33415f";
    const activeColor = styles.getPropertyValue("--wave-active").trim() || "#6aa9ff";
    const dur = getEffectiveDuration();
    const progress = Math.max(0, Math.min(1, currentTime / dur));
    const count = waveform.length;
    const step = w / count;
    const barW = Math.max(2, step * 0.62);
    for (let i = 0; i < count; i++) {{
      const amp = Math.max(0.12, Math.min(1, Number(waveform[i] || 0.2)));
      const bh = amp * (h - 14);
      const x = i * step + (step - barW) / 2;
      const y = (h - bh) / 2;
      ctx.fillStyle = (i / count) <= progress ? activeColor : idleColor;
      ctx.fillRect(x, y, barW, bh);
    }}
  }}

  function seekTo(sec) {{
    const dur = getEffectiveDuration();
    currentTime = Math.max(0, Math.min(dur, sec));
    if (hasAudio) {{
      try {{
        audio.currentTime = currentTime;
      }} catch (_e) {{}}
    }}
    updateUI();
  }}

  function setPlaying(nextPlaying) {{
    playing = Boolean(nextPlaying);
    playBtn.textContent = playing ? "Pause" : "Play";
    if (hasAudio) {{
      audio.playbackRate = playbackRate;
      if (playing) {{
        audio.play().catch(function () {{
          startSimClock();
        }});
      }} else {{
        audio.pause();
        stopSimClock();
      }}
    }} else if (playing) {{
      startSimClock();
    }} else {{
      stopSimClock();
    }}
  }}

  function startSimClock() {{
    stopSimClock();
    lastTickMs = performance.now();
    simTimer = setInterval(function () {{
      const now = performance.now();
      const dt = (now - lastTickMs) / 1000;
      lastTickMs = now;
      currentTime += dt * playbackRate;
      const dur = getEffectiveDuration();
      if (currentTime >= dur) {{
        currentTime = dur;
        setPlaying(false);
      }}
      updateUI();
    }}, 120);
  }}

  function stopSimClock() {{
    if (simTimer !== null) {{
      clearInterval(simTimer);
      simTimer = null;
    }}
  }}

  const chapterEls = [];
  chapters.forEach(function (ch) {{
    const li = document.createElement("li");
    li.className = "chapter-item";
    const head = document.createElement("div");
    head.className = "chapter-head";
    const titleSpan = document.createElement("span");
    titleSpan.textContent = ch.title || "Chapter";
    const tsSpan = document.createElement("span");
    tsSpan.className = "chapter-ts";
    tsSpan.textContent = formatTime(Number(ch.start_seconds || 0));
    head.appendChild(titleSpan);
    head.appendChild(tsSpan);
    li.appendChild(head);

    if (Array.isArray(ch.links) && ch.links.length) {{
      const linksWrap = document.createElement("div");
      linksWrap.className = "chapter-links";
      ch.links.forEach(function (lnk) {{
        const rawHref = String(lnk.href || "");
        const href = /^(?:https?:\\/\\/|\\/)/i.test(rawHref) ? rawHref : "";
        const badge = document.createElement(href ? "a" : "span");
        badge.className = "ref-badge";
        badge.textContent = lnk.label || lnk.kind || "ref";
        if (href) {{
          badge.setAttribute("href", href);
          badge.setAttribute("target", "_blank");
          badge.setAttribute("rel", "noopener noreferrer");
          badge.addEventListener("click", function (ev) {{
            ev.stopPropagation();
          }});
        }}
        linksWrap.appendChild(badge);
      }});
      li.appendChild(linksWrap);
    }}

    li.addEventListener("click", function () {{
      seekTo(Number(ch.start_seconds || 0));
    }});
    chapterListEl.appendChild(li);
    chapterEls.push({{ el: li, start: Number(ch.start_seconds || 0) }});

    const tick = document.createElement("div");
    tick.className = "chapter-tick";
    const pct = Math.max(0, Math.min(100, (Number(ch.start_seconds || 0) / duration) * 100));
    tick.style.left = pct + "%";
    tick.title = (ch.title || "Chapter") + " (" + formatTime(Number(ch.start_seconds || 0)) + ")";
    tick.addEventListener("click", function () {{
      seekTo(Number(ch.start_seconds || 0));
    }});
    ticksEl.appendChild(tick);
  }});
  if (!chapters.length) {{
    const empty = document.createElement("li");
    empty.className = "empty-state";
    empty.textContent = "No chapter markers available.";
    chapterListEl.appendChild(empty);
  }}

  const lineEls = [];
  transcript.forEach(function (line) {{
    const card = document.createElement("div");
    card.className = "line-item";
    const meta = document.createElement("div");
    meta.className = "line-meta";
    const badge = document.createElement("span");
    badge.className = "speaker-badge";
    badge.textContent = line.speaker || "Host";
    badge.style.backgroundColor = speakerColor(line.speaker || "Host");
    const ts = document.createElement("span");
    ts.className = "line-ts";
    ts.textContent = formatTime(Number(line.start_seconds || 0));
    meta.appendChild(badge);
    meta.appendChild(ts);

    const p = document.createElement("p");
    p.className = "line-text";
    p.textContent = line.text || "";

    card.appendChild(meta);
    card.appendChild(p);
    card.addEventListener("click", function () {{
      seekTo(Number(line.start_seconds || 0));
    }});
    transcriptListEl.appendChild(card);
    lineEls.push({{
      el: card,
      badge: badge,
      speaker: line.speaker || "Host",
      textLower: ((line.speaker || "") + " " + (line.text || "")).toLowerCase(),
      start: Number(line.start_seconds || 0),
      end: Number(line.end_seconds || 0),
    }});
  }});
  if (!transcript.length) {{
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No transcript lines available.";
    transcriptListEl.appendChild(empty);
  }}

  function refreshSpeakerColors() {{
    lineEls.forEach(function (item) {{
      item.badge.style.backgroundColor = speakerColor(item.speaker);
    }});
  }}

  function applySearch() {{
    const q = (searchInput.value || "").trim().toLowerCase();
    let shown = 0;
    lineEls.forEach(function (item) {{
      const match = !q || item.textLower.indexOf(q) !== -1;
      item.el.classList.toggle("hidden", !match);
      if (match) shown += 1;
    }});
    matchCountEl.textContent = q ? shown + " match" + (shown === 1 ? "" : "es") : lineEls.length + " lines";
  }}

  searchInput.addEventListener("input", applySearch);
  applySearch();

  function updateUI() {{
    const dur = getEffectiveDuration();
    timeNowEl.textContent = formatTime(currentTime);
    timeTotalEl.textContent = formatTime(dur);
    drawWaveform();

    let activeCh = -1;
    for (let i = 0; i < chapterEls.length; i++) {{
      if (currentTime >= chapterEls[i].start - 0.05) {{
        activeCh = i;
      }}
    }}
    chapterEls.forEach(function (item, idx) {{
      item.el.classList.toggle("active", idx === activeCh);
    }});

    lineEls.forEach(function (item) {{
      const isAct = currentTime >= item.start && currentTime < Math.max(item.end, item.start + 0.5);
      item.el.classList.toggle("active", isAct);
    }});
  }}

  function seekFromPointer(ev) {{
    const rect = waveWrap.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
    seekTo(frac * getEffectiveDuration());
  }}
  waveWrap.addEventListener("pointerdown", function (ev) {{
    dragging = true;
    seekFromPointer(ev);
  }});
  window.addEventListener("pointermove", function (ev) {{
    if (dragging) seekFromPointer(ev);
  }});
  window.addEventListener("pointerup", function () {{
    dragging = false;
  }});

  playBtn.addEventListener("click", function () {{ setPlaying(!playing); }});
  backBtn.addEventListener("click", function () {{ seekTo(currentTime - 5); }});
  fwdBtn.addEventListener("click", function () {{ seekTo(currentTime + 5); }});

  document.querySelectorAll(".speed-btn").forEach(function (btn) {{
    btn.addEventListener("click", function () {{
      playbackRate = Number(btn.getAttribute("data-speed") || "1.0");
      if (hasAudio) audio.playbackRate = playbackRate;
      document.querySelectorAll(".speed-btn").forEach(function (b) {{
        b.classList.toggle("active", b === btn);
      }});
    }});
  }});

  if (hasAudio) {{
    audio.addEventListener("timeupdate", function () {{
      currentTime = audio.currentTime || 0;
      updateUI();
    }});
    audio.addEventListener("loadedmetadata", function () {{
      updateUI();
    }});
    audio.addEventListener("ended", function () {{
      setPlaying(false);
    }});
  }}

  document.addEventListener("keydown", function (ev) {{
    const tag = (ev.target && ev.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") {{
      return;
    }}
    if (ev.key === " ") {{
      ev.preventDefault();
      setPlaying(!playing);
    }} else if (ev.key === "ArrowLeft") {{
      seekTo(currentTime - 5);
    }} else if (ev.key === "ArrowRight") {{
      seekTo(currentTime + 5);
    }} else if (ev.key === "/") {{
      ev.preventDefault();
      searchInput.focus();
    }}
  }});

  updateUI();
}})();
</script>
</body>
</html>
"""


def generate_episode_player(
    out_dir: Path | str,
    *,
    title: str = "Fractalpus Podcast Episode",
    audio_path: Path | str | None = None,
    script_path: Path | str | None = None,
    cuesheet: Mapping[str, Any] | None = None,
    show_notes_path: Path | str | None = None,
    metadata: Mapping[str, Any] | None = None,
    output_filename: str = "episode_player.html",
) -> Path:
    """Build and write a self-contained ``episode_player.html`` inside ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    meta = dict(metadata) if metadata else {}
    repo_url = _sanitize_href(str(meta.get("repo_url") or "")) if meta.get("repo_url") else None

    resolved_audio: Path | None = None
    if audio_path is not None:
        cand = Path(audio_path)
        if cand.exists():
            resolved_audio = cand
    else:
        for candidate_name in ("podcast.mp3", "podcast.wav"):
            cand = out / candidate_name
            if cand.exists():
                resolved_audio = cand
                break

    audio_src: str | None = None
    if resolved_audio is not None:
        try:
            audio_src = resolved_audio.resolve().relative_to(out.resolve()).as_posix()
            if not audio_src.startswith("./"):
                audio_src = f"./{audio_src}"
        except ValueError:
            audio_src = resolved_audio.name

    chapters: list[dict[str, Any]] = []
    transcript: list[dict[str, Any]] = []
    total_duration = 0.0

    # 1. Primary source: cuesheet
    if isinstance(cuesheet, Mapping):
        chapters, transcript, total_duration = _parse_cuesheet(
            cuesheet,
            repo_url=repo_url,
        )

    # 2. Fallback: script_path (or auto-discovered out_dir/script.md)
    if not transcript:
        cand_script = Path(script_path) if script_path is not None else (out / "script.md")
        if cand_script.exists():
            script_text = cand_script.read_text(encoding="utf-8", errors="replace")
            chapters, transcript, total_duration = _parse_script_markdown(
                script_text,
                repo_url=repo_url,
            )

    # 3. Fallback/enrichment: show_notes_path (or auto-discovered out_dir/show_notes.md)
    cand_notes = Path(show_notes_path) if show_notes_path is not None else (out / "show_notes.md")
    if cand_notes.exists():
        notes_text = cand_notes.read_text(encoding="utf-8", errors="replace")
        notes_chapters, extra_refs = _parse_show_notes(notes_text, repo_url=repo_url)
        if not chapters and notes_chapters:
            chapters = notes_chapters
        elif chapters and extra_refs:
            existing = {(lnk["kind"], lnk["label"]) for lnk in chapters[0].get("links", [])}
            for ref in extra_refs:
                key = (ref["kind"], ref["label"])
                if key not in existing:
                    chapters[0].setdefault("links", []).append(ref)
                    existing.add(key)

    # Optional WAV waveform extraction via stdlib wave.
    if resolved_audio is not None and resolved_audio.suffix.lower() == ".wav":
        wav_peaks = _compute_waveform_from_wav(resolved_audio, bars=_WAVEFORM_BARS)
        if wav_peaks:
            meta["waveform"] = wav_peaks
        try:
            with wave.open(str(resolved_audio), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    total_duration = max(total_duration, wf.getnframes() / float(rate))
        except (OSError, wave.Error, EOFError):
            pass

    html_doc = render_episode_player_html(
        title=title,
        audio_src=audio_src,
        chapters=chapters,
        transcript=transcript,
        metadata=meta,
        duration_seconds=total_duration if total_duration > 0 else None,
    )
    out_path = out / output_filename
    out_path.write_text(html_doc, encoding="utf-8")
    return out_path
