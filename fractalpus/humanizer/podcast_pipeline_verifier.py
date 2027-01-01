"""End-to-end 6-stage podcast pipeline verifier (pure Python stdlib + repo helpers).

Reuses ``fractalpus.humanizer.anti_slop_prose_gate`` for slop, leak, and
source-grounding checks instead of duplicating rules.
"""

from __future__ import annotations

import hashlib
import json
import re
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.humanizer.anti_slop_prose_gate import (
    audit_prose_slop,
    audit_s0_leaks_only,
    audit_source_grounding,
)

SCHEMA_VERSION = "podcast_pipeline_verdict.v1"

LOCAL_TTS_PROVIDERS: frozenset[str] = frozenset(
    {
        "kokoro",
        "piper",
        "local",
        "sapi",
        "espeak",
        "say",
        "local_kokoro",
        "coqui_local",
        "mlx_audio",
    }
)

CLOUD_TTS_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai",
        "elevenlabs",
        "gemini",
        "google",
        "azure",
        "aws",
        "polly",
        "cartesia",
        "deepgram",
        "playht",
        "cloud",
    }
)

# Matches **Host:** text, [Host]: text, or Host: text (optional leading "- ").
_SPEAKER_LINE_RE = re.compile(
    r"^\s*(?:-\s*)?(?:\*\*)?(?:\[)?([A-Za-z][A-Za-z0-9_ '.-]{0,40}?)(?:\])?(?:\*\*)?:(?:\*\*)?(.*)$"
)
_WORD_RE = re.compile(r"[A-Za-z0-9_'-]+")


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _make_stage(
    stage_id: str,
    name: str,
    *,
    ok: bool,
    status: str | None = None,
    evidence: Mapping[str, Any] | None = None,
    findings: Sequence[str] | None = None,
) -> dict[str, Any]:
    resolved_status = status if status in {"pass", "fail", "warn"} else ("pass" if ok else "fail")
    return {
        "stage_id": stage_id,
        "name": name,
        "ok": bool(ok),
        "status": resolved_status,
        "evidence": dict(evidence or {}),
        "findings": list(findings or ()),
    }


def _verify_source_grounding(
    script_text: str,
    source_text: str,
    *,
    min_anchor_recall: float = 0.50,
) -> dict[str, Any]:
    findings: list[str] = []
    if not (source_text or "").strip():
        return _make_stage(
            "source_grounding",
            "Source & Git-History Grounding",
            ok=False,
            evidence={
                "source_chars": 0,
                "script_chars": len(script_text or ""),
                "source_anchor_recall": 0.0,
            },
            findings=["source_text is empty; fail-closed on ungrounded podcast input."],
        )

    audit = audit_source_grounding(
        script_text,
        source_text,
        min_anchor_recall=min_anchor_recall,
    )
    ok = bool(audit.get("ok"))
    if not ok:
        for reason in audit.get("reasons", ()):
            findings.append(str(reason))
    return _make_stage(
        "source_grounding",
        "Source & Git-History Grounding",
        ok=ok,
        evidence={
            "source_chars": len(source_text),
            "script_chars": len(script_text or ""),
            "source_anchor_recall": float(audit.get("source_anchor_recall", 0.0)),
            "min_anchor_recall": float(min_anchor_recall),
            "ungrounded_timeline_count": int(audit.get("ungrounded_timeline_count", 0)),
            "currency_unit_distortion_count": int(audit.get("currency_unit_distortion_count", 0)),
        },
        findings=findings,
    )


def _parse_dialogue_turns(script_text: str) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for raw_line in (script_text or "").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SPEAKER_LINE_RE.match(raw_line)
        if not match:
            continue
        speaker = match.group(1).strip().strip("*[]").strip()
        utterance = match.group(2).strip()
        if speaker:
            turns.append((speaker, utterance))
    return turns


def _verify_dialogue_structure(
    script_text: str,
    *,
    max_speaker_share: float = 0.80,
) -> dict[str, Any]:
    turns = _parse_dialogue_turns(script_text)
    turn_counts: dict[str, int] = {}
    word_counts: dict[str, int] = {}
    empty_turns = 0
    findings: list[str] = []

    for speaker, utterance in turns:
        key = speaker.strip()
        turn_counts[key] = turn_counts.get(key, 0) + 1
        words = len(_WORD_RE.findall(utterance))
        word_counts[key] = word_counts.get(key, 0) + words
        if not utterance.strip():
            empty_turns += 1

    total_turns = len(turns)
    total_words = sum(word_counts.values())
    distinct_speakers = len(turn_counts)
    speaker_shares: dict[str, float] = {}
    if total_turns > 0:
        for speaker, count in turn_counts.items():
            speaker_shares[speaker] = round(count / total_turns, 4)

    if total_turns == 0:
        findings.append("No speaker turns parsed from script.")
    if distinct_speakers < 2:
        findings.append(
            f"Expected at least 2 distinct speakers/hosts, found {distinct_speakers}."
        )
    if empty_turns > 0:
        findings.append(f"Found {empty_turns} empty speaker turn(s).")
    if total_turns >= 4 and speaker_shares:
        dominant_speaker = max(speaker_shares, key=lambda s: speaker_shares[s])
        dominant_share = speaker_shares[dominant_speaker]
        if dominant_share > max_speaker_share:
            findings.append(
                f"Extreme turn imbalance: '{dominant_speaker}' has {dominant_share:.2%} "
                f"of turns (max allowed {max_speaker_share:.2%})."
            )

    ok = len(findings) == 0
    return _make_stage(
        "dialogue_structure",
        "Two-Host Dialogue Structure",
        ok=ok,
        evidence={
            "total_turns": total_turns,
            "total_words": total_words,
            "distinct_speakers": distinct_speakers,
            "empty_turns": empty_turns,
            "turn_counts": turn_counts,
            "word_counts": word_counts,
            "speaker_shares": speaker_shares,
            "max_speaker_share": float(max_speaker_share),
        },
        findings=findings,
    )


def _verify_anti_slop_cleanliness(script_text: str) -> dict[str, Any]:
    slop_audit = audit_prose_slop(script_text)
    s0_audit = audit_s0_leaks_only(script_text)
    findings: list[str] = []

    if not s0_audit.get("ok"):
        for reason in s0_audit.get("reasons", ()):
            findings.append(f"s0_leak: {reason}")
    if not slop_audit.get("ok"):
        for reason in slop_audit.get("reasons", ()):
            findings.append(f"slop: {reason}")

    ok = bool(s0_audit.get("ok")) and bool(slop_audit.get("ok"))
    return _make_stage(
        "anti_slop_cleanliness",
        "Anti-Slop & Leak Cleanliness",
        ok=ok,
        evidence={
            "word_count": int(slop_audit.get("word_count", 0)),
            "total_slop_findings": int(slop_audit.get("total_slop_findings", 0)),
            "secret_leak_count": int(s0_audit.get("secret_leak_count", 0)),
            "leaked_artifact_count": int(s0_audit.get("leaked_artifact_count", 0)),
            "contrast_not_x_its_y_count": int(slop_audit.get("contrast_not_x_its_y_count", 0)),
            "sycophant_opener_count": int(slop_audit.get("sycophant_opener_count", 0)),
        },
        findings=findings,
    )


def _inspect_audio_file(
    path: Path,
    *,
    min_duration_seconds: float,
    reported_duration_s: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    findings: list[str] = []
    entry: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "size_bytes": 0,
        "duration_seconds": None,
        "format": path.suffix.lower().lstrip("."),
    }
    if not path.exists() or not path.is_file():
        findings.append(f"Audio file missing: {path}")
        return entry, findings

    size_bytes = path.stat().st_size
    entry["size_bytes"] = size_bytes
    if size_bytes <= 0:
        findings.append(f"Audio file is empty (0 bytes): {path}")
        return entry, findings

    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate()
                if rate <= 0 or frames <= 0:
                    entry["duration_seconds"] = 0.0
                    findings.append(
                        f"WAV audio has zero duration (frames={frames}, rate={rate}): {path}"
                    )
                    return entry, findings
                duration = frames / float(rate)
                entry["duration_seconds"] = round(duration, 4)
                entry["frames"] = frames
                entry["sample_rate"] = rate
                if duration < min_duration_seconds:
                    findings.append(
                        f"WAV duration {duration:.4f}s below min_duration_seconds={min_duration_seconds:.4f}s: {path}"
                    )
        except (wave.Error, OSError, EOFError) as exc:
            findings.append(f"Corrupt or unreadable WAV file ({type(exc).__name__}): {path}")
            return entry, findings
    else:
        if reported_duration_s is None or reported_duration_s <= 0:
            findings.append(
                f"Non-WAV audio missing positive duration metadata: {path}"
            )
        else:
            entry["duration_seconds"] = round(float(reported_duration_s), 4)
            if reported_duration_s < min_duration_seconds:
                findings.append(
                    f"Reported audio duration {reported_duration_s:.4f}s below "
                    f"min_duration_seconds={min_duration_seconds:.4f}s: {path}"
                )

    return entry, findings


def _verify_audio_artifact(
    *,
    audio_paths: Sequence[str | Path] | None = None,
    manifest: Mapping[str, Any] | None = None,
    min_duration_seconds: float = 0.1,
) -> dict[str, Any]:
    inspected: list[dict[str, Any]] = []
    findings: list[str] = []

    candidates: list[tuple[Path, float | None]] = []
    for raw_path in audio_paths or ():
        candidates.append((Path(raw_path), None))

    if manifest:
        manifest_audio = manifest.get("audio_files") or manifest.get("outputs") or ()
        if isinstance(manifest_audio, Sequence) and not isinstance(manifest_audio, (str, bytes)):
            for item in manifest_audio:
                if isinstance(item, Mapping) and item.get("path"):
                    dur = item.get("duration_seconds", item.get("duration_s"))
                    dur_val = float(dur) if isinstance(dur, (int, float)) else None
                    candidates.append((Path(str(item["path"])), dur_val))
                elif isinstance(item, (str, Path)):
                    dur = manifest.get("duration_seconds", manifest.get("duration_s"))
                    dur_val = float(dur) if isinstance(dur, (int, float)) else None
                    candidates.append((Path(item), dur_val))
        elif manifest.get("audio_path"):
            dur = manifest.get("duration_seconds", manifest.get("duration_s"))
            dur_val = float(dur) if isinstance(dur, (int, float)) else None
            candidates.append((Path(str(manifest["audio_path"])), dur_val))

    if not candidates:
        return _make_stage(
            "audio_artifact",
            "Audio Artifact Presence & Duration",
            ok=False,
            evidence={"artifact_count": 0, "artifacts": []},
            findings=["No audio path or manifest audio entries provided."],
        )

    for path, reported_dur in candidates:
        entry, item_findings = _inspect_audio_file(
            path,
            min_duration_seconds=min_duration_seconds,
            reported_duration_s=reported_dur,
        )
        inspected.append(entry)
        findings.extend(item_findings)

    return _make_stage(
        "audio_artifact",
        "Audio Artifact Presence & Duration",
        ok=len(findings) == 0,
        evidence={
            "artifact_count": len(inspected),
            "min_duration_seconds": float(min_duration_seconds),
            "artifacts": inspected,
        },
        findings=findings,
    )


def _classify_tts_provider(provider: str | None) -> str:
    if not provider:
        return "unknown"
    norm = str(provider).strip().lower()
    if not norm:
        return "unknown"
    if norm in LOCAL_TTS_PROVIDERS:
        return "local"
    if norm in CLOUD_TTS_PROVIDERS:
        return "cloud"
    return "unknown"


def _verify_tts_provenance(
    *,
    tts_provider: str | None,
    reported_cost_usd: float | None = None,
    cost_receipt: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    tts_class = _classify_tts_provider(tts_provider)
    findings: list[str] = []
    cost_verified = False
    effective_cost = reported_cost_usd

    if tts_class == "unknown":
        findings.append(
            f"Unknown or missing TTS provider {tts_provider!r}; cannot verify provenance."
        )
    elif tts_class == "local":
        if reported_cost_usd is None or float(reported_cost_usd) == 0.0:
            effective_cost = 0.0
            cost_verified = True
        else:
            findings.append(
                f"Local TTS provider '{tts_provider}' reported non-zero cost "
                f"(${float(reported_cost_usd):.4f}); expected $0.00."
            )
    elif tts_class == "cloud":
        has_receipt = bool(cost_receipt and isinstance(cost_receipt, Mapping))
        if reported_cost_usd is None or float(reported_cost_usd) == 0.0:
            if has_receipt and (
                cost_receipt.get("free_tier") is True
                or cost_receipt.get("credit_applied") is True
                or cost_receipt.get("receipt_id")
            ):
                effective_cost = 0.0
                cost_verified = True
            else:
                findings.append(
                    f"Cloud TTS provider '{tts_provider}' claims $0 cost without explicit "
                    "free-tier/credit receipt."
                )
        elif has_receipt and (
            cost_receipt.get("receipt_id")
            or cost_receipt.get("invoice_id")
            or cost_receipt.get("amount_usd") is not None
        ):
            effective_cost = float(reported_cost_usd)
            cost_verified = True
        else:
            findings.append(
                f"Cloud TTS provider '{tts_provider}' reported cost "
                f"(${float(reported_cost_usd):.4f}) without receipt/provenance evidence."
            )

    stage = _make_stage(
        "tts_provenance",
        "TTS Provider & Cost Provenance",
        ok=len(findings) == 0,
        evidence={
            "tts_provider": tts_provider,
            "tts_class": tts_class,
            "reported_cost_usd": effective_cost,
            "cost_verified": cost_verified,
            "receipt_present": bool(cost_receipt),
        },
        findings=findings,
    )
    provenance_summary = {
        "tts_class": tts_class,
        "tts_provider": tts_provider,
        "reported_cost_usd": effective_cost,
        "cost_verified": cost_verified,
    }
    return stage, provenance_summary


def verify_podcast_pipeline(
    *,
    script_text: str,
    source_text: str = "",
    audio_paths: Sequence[str | Path] | None = None,
    manifest: Mapping[str, Any] | None = None,
    tts_provider: str | None = None,
    reported_cost_usd: float | None = None,
    cost_receipt: Mapping[str, Any] | None = None,
    min_duration_seconds: float = 0.1,
    max_speaker_share: float = 0.80,
    min_anchor_recall: float = 0.50,
) -> dict[str, Any]:
    """Run all 6 podcast pipeline verification stages and emit a structured verdict receipt."""
    s1 = _verify_source_grounding(
        script_text,
        source_text,
        min_anchor_recall=min_anchor_recall,
    )
    s2 = _verify_dialogue_structure(
        script_text,
        max_speaker_share=max_speaker_share,
    )
    s3 = _verify_anti_slop_cleanliness(script_text)
    s4 = _verify_audio_artifact(
        audio_paths=audio_paths,
        manifest=manifest,
        min_duration_seconds=min_duration_seconds,
    )
    s5, prov_meta = _verify_tts_provenance(
        tts_provider=tts_provider,
        reported_cost_usd=reported_cost_usd,
        cost_receipt=cost_receipt,
    )

    pre_stages = [s1, s2, s3, s4, s5]
    failed_stages = [s["stage_id"] for s in pre_stages if not s["ok"]]
    overall_ok = len(failed_stages) == 0
    verdict = "PASS" if overall_ok else "FAIL"

    s6 = _make_stage(
        "verdict_receipt",
        "Verdict & Stage Receipt Emission",
        ok=overall_ok,
        evidence={
            "stages_checked": len(pre_stages),
            "stages_passed": len(pre_stages) - len(failed_stages),
            "failed_stages": failed_stages,
            "verdict": verdict,
        },
        findings=(
            []
            if overall_ok
            else [f"Pipeline failed {len(failed_stages)} stage(s): {', '.join(failed_stages)}."]
        ),
    )

    stages = [*pre_stages, s6]
    summary = (
        f"PASS: all {len(pre_stages)} verification stages passed."
        if overall_ok
        else f"FAIL: {len(failed_stages)} stage(s) failed ({', '.join(failed_stages)})."
    )

    provenance = {
        **prov_meta,
        "script_sha256": _sha256_text(script_text),
        "source_sha256": _sha256_text(source_text),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": overall_ok,
        "verdict": verdict,
        "stages": stages,
        "failed_stages": failed_stages,
        "summary": summary,
        "provenance": provenance,
    }


def write_pipeline_receipt(receipt: Mapping[str, Any], out_path: str | Path) -> Path:
    """Write a pipeline verdict receipt JSON file cleanly."""
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(dict(receipt), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest
