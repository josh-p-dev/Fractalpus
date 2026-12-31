"""Automatic Wave-Wrap Executive Audio Briefings grounded in real wave receipts."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.podcast.glossary import apply_pronunciation_glossary
from fractalpus.podcast.tts_providers.router import (
    select_tts_provider,
    synthesize_with_router,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "WaveReceiptSnapshot",
    "build_wave_wrap_script",
    "collect_wave_receipts",
    "generate_wave_wrap_briefing",
    "render_wave_wrap_json",
    "render_wave_wrap_markdown",
]

_PR_NUMBER_RE = re.compile(r"\(#(\d+)\)")
_MERGE_PR_RE = re.compile(r"Merge pull request #(\d+)\b", re.IGNORECASE)
_EPIC_TOKEN_RE = re.compile(r"(?:#(\d+)|epic[:\s-]+#?(\d+))", re.IGNORECASE)
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_DEFAULT_VOICES: tuple[str, str] = ("af_heart", "am_michael")


@dataclass
class WaveReceiptSnapshot:
    """Real wave receipt snapshot collected from git history and ``.ops/`` state."""

    wave_id: str
    merged_prs: list[dict[str, Any]] = field(default_factory=list)
    closed_epics: list[str] = field(default_factory=list)
    wiring_deltas: dict[str, Any] = field(default_factory=dict)
    cost_arbitrage_savings: dict[str, Any] = field(default_factory=dict)
    open_blockers: list[str] = field(default_factory=list)
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_git(repo_root: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _collect_merged_prs(
    repo_root: Path,
    *,
    since_ref: str | None = None,
    commit_limit: int = 15,
) -> tuple[list[dict[str, Any]], str]:
    limit = max(1, int(commit_limit))
    git_args = ["log", f"-n{limit}", "--format=%H%x1f%h%x1f%s%x1f%aI"]
    if since_ref:
        git_args.append(f"{since_ref}..HEAD")

    raw_log = _run_git(repo_root, git_args)
    if not raw_log:
        branch = (_run_git(repo_root, ["rev-parse", "--short", "HEAD"]) or "unknown").strip()
        return [], f"wave-{branch}"

    merged_prs: list[dict[str, Any]] = []
    seen_prs: set[int] = set()
    head_sha = "unknown"

    for line in raw_log.splitlines():
        parts = line.split("\x1f")
        if len(parts) < 4:
            continue
        full_sha, short_sha, subject, committed_at = parts[0], parts[1], parts[2].strip(), parts[3].strip()
        if head_sha == "unknown" and short_sha:
            head_sha = short_sha

        pr_match = _PR_NUMBER_RE.search(subject) or _MERGE_PR_RE.search(subject)
        pr_number = int(pr_match.group(1)) if pr_match else None
        if pr_number is not None and pr_number in seen_prs:
            continue
        if pr_number is not None:
            seen_prs.add(pr_number)

        merged_prs.append(
            {
                "pr": pr_number,
                "sha": short_sha,
                "full_sha": full_sha,
                "title": subject,
                "committed_at": committed_at,
            }
        )

    wave_id = f"wave-{head_sha}"
    return merged_prs, wave_id


def _load_ops_mission(repo_root: Path) -> dict[str, Any]:
    mission_path = repo_root / ".ops" / "MISSION.json"
    if not mission_path.is_file():
        return {}
    try:
        data = json.loads(mission_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_ops_current_md(repo_root: Path) -> str:
    current_path = repo_root / ".ops" / "CURRENT.md"
    if not current_path.is_file():
        return ""
    try:
        return current_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _extract_blockers_from_markdown(text: str) -> list[str]:
    if not text:
        return []
    blockers: list[str] = []
    in_blocker_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        lower = line.lower()
        if line.startswith("#"):
            in_blocker_section = "blocker" in lower or "risk" in lower
            continue
        if not in_blocker_section:
            continue
        if line.startswith(("-", "*")):
            item = line.lstrip("-* ").strip()
            if item and item.lower() not in {"none", "n/a", "tbd", "-"}:
                blockers.append(item)
    return blockers


def _extract_closed_epics_from_markdown(text: str) -> list[str]:
    if not text:
        return []
    epics: list[str] = []
    seen: set[str] = set()
    in_closed_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        lower = line.lower()
        if line.startswith("#"):
            in_closed_section = "closed" in lower and "epic" in lower
            continue
        if not in_closed_section:
            continue
        if line.startswith(("-", "*")):
            item = line.lstrip("-* ").strip()
            if not item or item.lower() in {"none", "n/a", "-"}:
                continue
            match = _EPIC_TOKEN_RE.search(item)
            label = f"#{match.group(1) or match.group(2)}" if match else item
            if label not in seen:
                seen.add(label)
                epics.append(label)
    return epics


def collect_wave_receipts(
    repo_root: Path | str = ".",
    *,
    since_ref: str | None = None,
    commit_limit: int = 15,
) -> WaveReceiptSnapshot:
    """Gather real wave receipts from git history and ``.ops/`` state without inventing data."""
    root = Path(repo_root).resolve()
    merged_prs, derived_wave_id = _collect_merged_prs(
        root,
        since_ref=since_ref,
        commit_limit=commit_limit,
    )
    mission = _load_ops_mission(root)
    current_md = _load_ops_current_md(root)

    wave_id = str(mission.get("wave_id") or derived_wave_id).strip() or derived_wave_id

    closed_epics: list[str] = []
    raw_epics = mission.get("closed_epics")
    if isinstance(raw_epics, list):
        for entry in raw_epics:
            text = str(entry).strip()
            if text:
                closed_epics.append(text)
    if not closed_epics:
        closed_epics = _extract_closed_epics_from_markdown(current_md)

    raw_blockers = mission.get("open_blockers")
    open_blockers: list[str] = []
    if isinstance(raw_blockers, list):
        for entry in raw_blockers:
            text = str(entry).strip()
            if text:
                open_blockers.append(text)
    if not open_blockers:
        open_blockers = _extract_blockers_from_markdown(current_md)

    raw_wiring = mission.get("wiring_deltas")
    wiring_deltas: dict[str, Any] = dict(raw_wiring) if isinstance(raw_wiring, dict) else {}

    raw_savings = mission.get("cost_arbitrage_savings")
    cost_arbitrage_savings: dict[str, Any] = (
        dict(raw_savings) if isinstance(raw_savings, dict) else {}
    )

    return WaveReceiptSnapshot(
        wave_id=wave_id,
        merged_prs=merged_prs,
        closed_epics=closed_epics,
        wiring_deltas=wiring_deltas,
        cost_arbitrage_savings=cost_arbitrage_savings,
        open_blockers=open_blockers,
    )


def _format_pr_summary(merged_prs: list[dict[str, Any]]) -> str:
    if not merged_prs:
        return "Zero merged PR commits were recorded in this window."
    snippets: list[str] = []
    for item in merged_prs[:5]:
        pr_num = item.get("pr")
        title = str(item.get("title") or "").strip()
        sha = str(item.get("sha") or "").strip()
        if pr_num is not None:
            snippets.append(f"PR #{pr_num}: {title}")
        elif title:
            snippets.append(f"{sha} {title}".strip())
    more = len(merged_prs) - len(snippets)
    summary = f"We recorded {len(merged_prs)} commit entries. " + "; ".join(snippets) + "."
    if more > 0:
        summary += f" Plus {more} additional commit entries in the receipt."
    return summary


def _format_wiring_summary(wiring_deltas: dict[str, Any]) -> str:
    if not wiring_deltas:
        return "No wiring delta metrics were attached to this wave snapshot."
    parts = [f"{key}={value}" for key, value in sorted(wiring_deltas.items())]
    return "Wiring deltas recorded: " + ", ".join(parts) + "."


def _format_savings_summary(cost_arbitrage_savings: dict[str, Any]) -> str:
    if not cost_arbitrage_savings:
        return "No cost arbitrage savings receipts were recorded for this wave."
    parts = [f"{key}={value}" for key, value in sorted(cost_arbitrage_savings.items())]
    return "Cost arbitrage receipts: " + ", ".join(parts) + "."


def build_wave_wrap_script(
    snapshot: WaveReceiptSnapshot,
    *,
    hosts: tuple[str, str] = ("Alex", "Sam"),
    apply_pronunciation: bool = True,
) -> dict[str, Any]:
    """Build a fact-grounded two-host executive briefing script strictly from ``snapshot``."""
    host_a, host_b = hosts[0], hosts[1]
    raw_segments: list[tuple[str, str, str]] = []

    raw_segments.append(
        (
            host_a,
            f"Wave wrap executive briefing for {snapshot.wave_id}.",
            "wave_id",
        )
    )
    raw_segments.append(
        (
            host_b,
            _format_pr_summary(snapshot.merged_prs),
            "merged_prs",
        )
    )

    if snapshot.closed_epics:
        raw_segments.append(
            (
                host_a,
                f"Closed epics in this wave: {', '.join(snapshot.closed_epics)}.",
                "closed_epics",
            )
        )
    else:
        raw_segments.append(
            (
                host_a,
                "No closed epics were recorded in this snapshot.",
                "closed_epics",
            )
        )

    raw_segments.append(
        (
            host_b,
            _format_wiring_summary(snapshot.wiring_deltas),
            "wiring_deltas",
        )
    )
    raw_segments.append(
        (
            host_a,
            _format_savings_summary(snapshot.cost_arbitrage_savings),
            "cost_arbitrage_savings",
        )
    )

    if snapshot.open_blockers:
        raw_segments.append(
            (
                host_b,
                f"Open blockers to track: {'; '.join(snapshot.open_blockers)}.",
                "open_blockers",
            )
        )
    else:
        raw_segments.append(
            (
                host_b,
                "Zero open blockers were recorded in the wave receipt.",
                "open_blockers",
            )
        )

    turns: list[dict[str, str]] = []
    raw_lines: list[str] = []
    spoken_lines: list[str] = []
    any_pronunciation_applied = False

    for speaker, text, source_field in raw_segments:
        spoken_text = apply_pronunciation_glossary(text) if apply_pronunciation else text
        if apply_pronunciation:
            any_pronunciation_applied = True
        turns.append(
            {
                "speaker": speaker,
                "text": text,
                "spoken_text": spoken_text,
                "source_field": source_field,
            }
        )
        raw_lines.append(f"{speaker}: {text}")
        spoken_lines.append(f"{speaker}: {spoken_text}")

    grounded_facts_count = (
        len(snapshot.merged_prs)
        + len(snapshot.closed_epics)
        + len(snapshot.wiring_deltas)
        + len(snapshot.cost_arbitrage_savings)
        + len(snapshot.open_blockers)
    )

    return {
        "wave_id": snapshot.wave_id,
        "hosts": [host_a, host_b],
        "turns": turns,
        "raw_script": "\n".join(raw_lines),
        "spoken_script": "\n".join(spoken_lines),
        "glossary_applied": bool(apply_pronunciation and any_pronunciation_applied),
        "grounded_facts_count": grounded_facts_count,
    }


def _build_cuesheet(script: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    hosts = list(script.get("hosts") or ["Alex", "Sam"])
    voice_map: dict[str, str] = {}
    for idx, speaker in enumerate(hosts):
        voice_map[str(speaker)] = _DEFAULT_VOICES[idx % len(_DEFAULT_VOICES)]

    segments: list[dict[str, Any]] = []
    for idx, turn in enumerate(script.get("turns") or [], start=1):
        speaker = str(turn.get("speaker") or hosts[0])
        spoken_text = str(turn.get("spoken_text") or turn.get("text") or "").strip()
        if not spoken_text:
            continue
        segments.append(
            {
                "segment_id": f"wrap-{idx:04d}",
                "speaker": speaker,
                "voice": voice_map.get(speaker, _DEFAULT_VOICES[0]),
                "text": spoken_text,
            }
        )

    cuesheet = {
        "schema": "cue_sheet.v1",
        "title": f"Wave Wrap Executive Briefing ({script.get('wave_id', 'wave')})",
        "chapters": [
            {
                "chapter_id": "wave-wrap",
                "title": "Executive Wave Wrap",
                "segments": segments,
            }
        ],
    }
    return cuesheet, voice_map


def _find_audio_artifact(manifest: dict[str, Any], out_dir: Path) -> Path | None:
    for key in ("master_audio_path", "audio_path", "output_path"):
        candidate = manifest.get(key)
        if candidate:
            path = Path(str(candidate))
            if not path.is_absolute():
                path = out_dir / path
            if path.is_file():
                return path
    for pattern in ("*.mp3", "*.wav", "*.m4a", "*.ogg"):
        found = sorted(out_dir.rglob(pattern))
        if found:
            return found[0]
    return None


def _safe_wave_slug(wave_id: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", wave_id.strip()).strip("-.")
    return cleaned or "wave-wrap"


def _normalize_wave_wrap_payload(
    snapshot_or_receipt: WaveReceiptSnapshot | Mapping[str, Any],
) -> tuple[dict[str, Any], str | None]:
    mode: str | None = None
    if isinstance(snapshot_or_receipt, WaveReceiptSnapshot):
        raw: dict[str, Any] = snapshot_or_receipt.to_dict()
    elif isinstance(snapshot_or_receipt, Mapping):
        if isinstance(snapshot_or_receipt.get("snapshot"), Mapping):
            raw = dict(snapshot_or_receipt["snapshot"])
            raw_mode = snapshot_or_receipt.get("mode")
            mode = str(raw_mode) if raw_mode is not None else None
        else:
            raw = dict(snapshot_or_receipt)
    else:
        raise TypeError("snapshot_or_receipt must be a WaveReceiptSnapshot or Mapping")

    normalized = {
        "wave_id": str(raw.get("wave_id") or "wave-unknown"),
        "merged_prs": list(raw.get("merged_prs") or []),
        "closed_epics": [str(item) for item in (raw.get("closed_epics") or [])],
        "wiring_deltas": (
            dict(raw["wiring_deltas"])
            if isinstance(raw.get("wiring_deltas"), Mapping)
            else {}
        ),
        "cost_arbitrage_savings": (
            dict(raw["cost_arbitrage_savings"])
            if isinstance(raw.get("cost_arbitrage_savings"), Mapping)
            else {}
        ),
        "open_blockers": [str(item) for item in (raw.get("open_blockers") or [])],
        "generated_at": str(raw.get("generated_at") or ""),
    }
    return normalized, mode


def render_wave_wrap_markdown(
    snapshot_or_receipt: WaveReceiptSnapshot | Mapping[str, Any],
) -> str:
    """Render a deterministic Markdown summary for a wave receipt snapshot or receipt dict."""
    data, mode = _normalize_wave_wrap_payload(snapshot_or_receipt)
    lines: list[str] = [f"# Wave Wrap: {data['wave_id']}", ""]

    meta_parts: list[str] = []
    if data["generated_at"]:
        meta_parts.append(f"Generated: `{data['generated_at']}`")
    if mode:
        meta_parts.append(f"Mode: `{mode}`")
    if meta_parts:
        lines.extend([" | ".join(meta_parts), ""])

    lines.append("## Merged PRs")
    if data["merged_prs"]:
        for item in data["merged_prs"]:
            if isinstance(item, Mapping):
                pr_num = item.get("pr")
                sha = str(item.get("sha") or "").strip()
                title = str(item.get("title") or "").strip()
                prefix = f"PR #{pr_num}" if pr_num is not None else (sha or "commit")
                lines.append(f"- {prefix}: {title}" if title else f"- {prefix}")
            else:
                lines.append(f"- {item}")
    else:
        lines.append("- None recorded.")
    lines.append("")

    lines.append("## Closed Epics")
    if data["closed_epics"]:
        lines.extend(f"- {epic}" for epic in data["closed_epics"])
    else:
        lines.append("- None recorded.")
    lines.append("")

    lines.append("## Wiring Deltas")
    if data["wiring_deltas"]:
        lines.extend(
            f"- `{key}`: {value}"
            for key, value in sorted(data["wiring_deltas"].items())
        )
    else:
        lines.append("- None recorded.")
    lines.append("")

    lines.append("## Cost Arbitrage Savings")
    if data["cost_arbitrage_savings"]:
        lines.extend(
            f"- `{key}`: {value}"
            for key, value in sorted(data["cost_arbitrage_savings"].items())
        )
    else:
        lines.append("- None recorded.")
    lines.append("")

    lines.append("## Open Blockers")
    if data["open_blockers"]:
        lines.extend(f"- {blocker}" for blocker in data["open_blockers"])
    else:
        lines.append("- None recorded.")

    return "\n".join(lines)


def render_wave_wrap_json(
    snapshot_or_receipt: WaveReceiptSnapshot | Mapping[str, Any],
) -> str:
    """Render a deterministic JSON summary for a wave receipt snapshot or receipt dict."""
    data, mode = _normalize_wave_wrap_payload(snapshot_or_receipt)
    payload: dict[str, Any] = dict(data)
    if mode is not None:
        payload["mode"] = mode
    return json.dumps(payload, indent=2, sort_keys=True)


def generate_wave_wrap_briefing(
    repo_root: Path | str = ".",
    *,
    out_dir: Path | str | None = None,
    snapshot: WaveReceiptSnapshot | None = None,
    since_ref: str | None = None,
    tts_provider: str = "auto",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate a grounded wave-wrap briefing and synthesize audio only when available."""
    root = Path(repo_root).resolve()
    target_dir = (
        Path(out_dir).resolve()
        if out_dir is not None
        else (root / ".ops" / "podcasts" / "wave-wrap")
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    resolved_snapshot = (
        snapshot
        if snapshot is not None
        else collect_wave_receipts(root, since_ref=since_ref)
    )
    script = build_wave_wrap_script(resolved_snapshot)

    mode = "offline_dry_run"
    audio_synthesized = False
    audio_path: str | None = None
    provider_id: str | None = None
    tts_reason = "dry_run_requested"

    if not dry_run:
        routing = select_tts_provider(tts_provider)
        selected_id = routing.get("selected_provider")
        if not selected_id:
            tts_reason = str(routing.get("reason") or "no_available_tts_provider")
        else:
            cuesheet, voice_map = _build_cuesheet(script)
            audio_dir = target_dir / _safe_wave_slug(resolved_snapshot.wave_id)
            manifest, router_receipt = synthesize_with_router(
                cuesheet,
                audio_dir,
                voice_map=voice_map,
                preference=tts_provider,
            )
            provider_id = str(
                manifest.get("provider_id")
                or router_receipt.get("selected_provider")
                or selected_id
            )
            found_audio = (
                _find_audio_artifact(manifest, audio_dir)
                if manifest.get("ok")
                else None
            )
            if found_audio is not None:
                mode = "audio_synthesized"
                audio_synthesized = True
                audio_path = str(found_audio)
                tts_reason = f"synthesized_via:{provider_id}"
            else:
                tts_reason = str(
                    manifest.get("error") or "tts_synthesis_produced_no_audio"
                )

    receipt_path = target_dir / f"{_safe_wave_slug(resolved_snapshot.wave_id)}.json"
    receipt: dict[str, Any] = {
        "ok": True,
        "wave_id": resolved_snapshot.wave_id,
        "mode": mode,
        "audio_synthesized": audio_synthesized,
        "audio_path": audio_path,
        "provider_id": provider_id,
        "tts_reason": tts_reason,
        "receipt_path": str(receipt_path),
        "snapshot": resolved_snapshot.to_dict(),
        "script": script,
    }
    receipt_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return receipt
