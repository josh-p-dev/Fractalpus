"""Lightweight, fail-open closeout/retire auto-ingestion into Reopen Radar & .ops/ memory.

Ensures ``.ops/graveyard.jsonl``, ``.ops/epistemic_memory/closeout_events.jsonl``,
and ``.ops/reopen_radar.jsonl`` grow organically whenever a PR merges or a shift
closes with ``DONE.json`` / ``deliverable.md`` / held review findings / falsified
hypotheses — instead of sitting at ``total=0`` after 55+ merges.

Performance & safety invariants:
- Fail-open: never breaks ``fractalpus bus retire`` or ``merge-closeout``.
- Fast: bounded file reads (<=8 KiB for ``deliverable.md``), atomic/append-safe writes (<20ms).
- Idempotent/deduped: deterministic ``hypothesis_id`` / ``entry_id`` prevents duplicate spam.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.reopen_radar.autonomic_feedback import run_autonomic_feedback
from fractalpus.reopen_radar.registry import ReopenRadarRegistry

MAX_DELIVERABLE_READ_BYTES = 8192
EPISTEMIC_CLOSEOUT_REL = pathlib.Path("epistemic_memory") / "closeout_events.jsonl"
GRAVEYARD_REL = pathlib.Path("graveyard.jsonl")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_jsonl_safe(path: pathlib.Path, record: Mapping[str, Any]) -> bool:
    """Append a single JSON object line atomically (O_APPEND / line-buffered) with fsync."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(path), flags, 0o644)
        try:
            os.write(fd, line)
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def _extract_deliverable_signals(deliverable_path: pathlib.Path | None) -> tuple[str, list[str]]:
    """Read <=8 KiB of deliverable.md to extract a 1-line summary and any held/deferred bullets."""
    if deliverable_path is None or not deliverable_path.is_file():
        return "", []
    try:
        with deliverable_path.open("rb") as fh:
            raw = fh.read(MAX_DELIVERABLE_READ_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return "", []

    summary = ""
    findings: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if not summary and not s.startswith("```"):
            cleaned = s.lstrip("#").strip()
            if cleaned:
                summary = cleaned[:200]
        lower = s.lower()
        if s.startswith(("-", "*")) and any(
            tok in lower for tok in ("held", "deferred", "falsified", "follow-up", "follow up", "reopen", "caveat")
        ):
            findings.append(s.lstrip("-* ").strip()[:240])
            if len(findings) >= 5:
                break
    return summary, findings


def _collect_string_items(sources: Sequence[Mapping[str, Any]], keys: tuple[str, ...]) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for src in sources:
        for key in keys:
            raw = src.get(key)
            if isinstance(raw, str) and raw.strip():
                val = raw.strip()
                if val not in seen:
                    seen.add(val)
                    items.append(val)
            elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                for entry in raw:
                    if isinstance(entry, str) and entry.strip():
                        val = entry.strip()
                    elif isinstance(entry, Mapping):
                        val = str(
                            entry.get("summary")
                            or entry.get("claim")
                            or entry.get("title")
                            or entry.get("detail")
                            or entry.get("reason")
                            or ""
                        ).strip()
                    else:
                        val = ""
                    if val and val not in seen:
                        seen.add(val)
                        items.append(val)
    return items


def _resolve_deliverable_path(
    repo_root: pathlib.Path,
    sources: Sequence[Mapping[str, Any]],
    explicit_path: pathlib.Path | str | None,
) -> pathlib.Path | None:
    if explicit_path is not None:
        p = pathlib.Path(explicit_path)
        return p if p.is_file() else None
    for src in sources:
        for key in ("deliverable_path", "deliverable", "deliverable_md"):
            raw = src.get(key)
            if isinstance(raw, (str, pathlib.Path)) and str(raw).strip():
                cand = pathlib.Path(str(raw).strip())
                if not cand.is_absolute():
                    cand = repo_root / cand
                if cand.is_file():
                    return cand
    return None


def auto_ingest_closeout_memory(
    *,
    repo_root: pathlib.Path | str,
    ops_dir: pathlib.Path | str | None = None,
    cid: str = "",
    card: Mapping[str, Any] | None = None,
    ctx: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    done_data: Mapping[str, Any] | None = None,
    deliverable_path: pathlib.Path | str | None = None,
    five_state: str = "",
    task_family: str = "",
) -> dict[str, Any]:
    """Auto-populate ``.ops/epistemic_memory``, ``.ops/graveyard.jsonl``, and ``reopen_radar``.

    Triggered on PR merge / shift retire / DONE.json settlement. Strictly fail-open.
    """
    root = pathlib.Path(repo_root).expanduser().resolve()
    target_ops = pathlib.Path(ops_dir).expanduser().resolve() if ops_dir is not None else (root / ".ops")
    result: dict[str, Any] = {
        "ok": True,
        "epistemic_memory_appended": False,
        "graveyard_appended": 0,
        "reopen_radar_registered": 0,
    }
    if not target_ops.exists():
        return result

    sources: list[Mapping[str, Any]] = [
        s for s in (done_data, evidence, ctx, card) if isinstance(s, Mapping)
    ]
    if not sources and not cid:
        return result

    pr_number: int | None = None
    candidate_sha = ""
    slot = ""
    summary = ""
    merged = False
    for src in sources:
        if pr_number is None:
            raw_pr = src.get("pr_number")
            if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) and raw_pr > 0:
                pr_number = raw_pr
        if not candidate_sha:
            for k in ("candidate_sha", "commit_sha", "head_sha", "sha"):
                v = str(src.get(k) or "").strip()
                if v:
                    candidate_sha = v
                    break
        if not slot:
            slot = str(src.get("slot") or "").strip()
        if not summary:
            for k in ("summary", "title", "deliverable_summary", "mission"):
                v = str(src.get(k) or "").strip()
                if v:
                    summary = v[:240]
                    break
        if src.get("merged") is True or src.get("verified_pass") is True:
            merged = True

    deliv_path = _resolve_deliverable_path(root, sources, deliverable_path)
    deliv_summary, deliv_findings = _extract_deliverable_signals(deliv_path)
    if not summary and deliv_summary:
        summary = deliv_summary

    held_findings = _collect_string_items(
        sources,
        ("held_findings", "review_findings", "deferred_items", "follow_ups", "open_questions"),
    )
    for item in deliv_findings:
        if item not in held_findings:
            held_findings.append(item)

    falsified = _collect_string_items(
        sources,
        ("falsified_hypotheses", "falsified", "scars", "lessons", "failure_reason", "blocker"),
    )

    now_iso = _utc_now_iso()
    eff_family = str(task_family or "general").strip() or "general"
    eff_state = str(five_state or ("VERIFIED_PASS" if merged else "CLOSEOUT")).strip()
    ident_seed = f"{cid}|{pr_number or ''}|{candidate_sha}|{eff_state}|{summary[:60]}"
    entry_hash = hashlib.sha256(ident_seed.encode("utf-8")).hexdigest()[:12]

    # Only ingest if we have a real closeout signal (merged PR, DONE.json, deliverable, held finding, or falsified item)
    has_signal = bool(
        pr_number is not None
        or done_data
        or deliv_path is not None
        or held_findings
        or falsified
        or merged
        or summary
    )
    if not has_signal:
        return result

    # 1. Append to .ops/epistemic_memory/closeout_events.jsonl
    ep_record = {
        "schema_version": "CloseoutMemoryEventV1",
        "entry_id": f"cm-{entry_hash}",
        "timestamp_utc": now_iso,
        "conversation_id": cid,
        "slot": slot,
        "pr_number": pr_number,
        "candidate_sha": candidate_sha,
        "outcome_state": eff_state,
        "task_family": eff_family,
        "merged": merged,
        "summary": summary or (f"PR #{pr_number} closeout" if pr_number else f"Shift {cid[:8]} closeout"),
        "held_findings_count": len(held_findings),
        "falsified_count": len(falsified),
    }
    if _append_jsonl_safe(target_ops / EPISTEMIC_CLOSEOUT_REL, ep_record):
        result["epistemic_memory_appended"] = True

    # 2. Append structured entries to .ops/graveyard.jsonl
    gy_path = target_ops / GRAVEYARD_REL
    gy_records: list[dict[str, Any]] = []
    for idx, item in enumerate(falsified[:5]):
        gy_records.append(
            {
                "id": f"gy-{entry_hash}-f{idx}",
                "kind": "falsified_hypothesis",
                "timestamp_utc": now_iso,
                "conversation_id": cid,
                "pr_number": pr_number,
                "candidate_sha": candidate_sha,
                "outcome_state": eff_state,
                "task_family": eff_family,
                "summary": item[:240],
                "tags": [eff_family, "auto_ingest", "falsified"],
            }
        )
    for idx, item in enumerate(held_findings[:5]):
        gy_records.append(
            {
                "id": f"gy-{entry_hash}-h{idx}",
                "kind": "held_review_finding",
                "timestamp_utc": now_iso,
                "conversation_id": cid,
                "pr_number": pr_number,
                "candidate_sha": candidate_sha,
                "outcome_state": eff_state,
                "task_family": eff_family,
                "summary": item[:240],
                "tags": [eff_family, "auto_ingest", "held_finding"],
            }
        )
    if not gy_records and (merged or pr_number is not None or done_data):
        gy_records.append(
            {
                "id": f"gy-{entry_hash}-c0",
                "kind": "closeout_receipt",
                "timestamp_utc": now_iso,
                "conversation_id": cid,
                "pr_number": pr_number,
                "candidate_sha": candidate_sha,
                "outcome_state": eff_state,
                "task_family": eff_family,
                "summary": ep_record["summary"],
                "tags": [eff_family, "auto_ingest", "closeout"],
            }
        )
    for rec in gy_records:
        if _append_jsonl_safe(gy_path, rec):
            result["graveyard_appended"] += 1

    # 3. Populate .ops/reopen_radar.jsonl via ReopenRadarRegistry
    try:
        reg = ReopenRadarRegistry(
            store_path=target_ops / "reopen_radar.jsonl",
            repo_root=root,
        )
        registered = 0
        dormant_items = list(held_findings[:3]) + list(falsified[:3])
        for idx, text in enumerate(dormant_items):
            hid = f"auto-{entry_hash}-{idx}"
            reg.register(
                hypothesis_id=hid,
                title=text[:120],
                description=text,
                tags=(eff_family, "auto_ingest"),
                reason_deferred=f"closeout:{eff_state}",
                proposed_wave_action="re-evaluate in future wave",
                status="dormant",
                metadata={
                    "source_ref": f"retire:{cid}" if cid else "closeout",
                    "pr_number": pr_number,
                    "candidate_sha": candidate_sha,
                    "task_family": eff_family,
                },
            )
            registered += 1

        if registered == 0 and (merged or pr_number is not None or done_data):
            hid = f"closeout-pr-{pr_number}" if pr_number is not None else f"closeout-{entry_hash}"
            reg.register(
                hypothesis_id=hid,
                title=ep_record["summary"][:120],
                description=ep_record["summary"],
                tags=(eff_family, "auto_ingest", "closeout"),
                reason_deferred="merged_closeout_receipt",
                proposed_wave_action="completed",
                status="retired",
                metadata={
                    "source_ref": f"retire:{cid}" if cid else "closeout",
                    "pr_number": pr_number,
                    "candidate_sha": candidate_sha,
                    "task_family": eff_family,
                },
            )
            registered += 1

        result["reopen_radar_registered"] = registered
    except Exception as exc:  # noqa: BLE001
        result["reopen_radar_error"] = f"{type(exc).__name__}: {exc}"

    # 4. Run read-only autonomic feedback summary (fail-open, zero extra mutations).
    try:
        fb_report = run_autonomic_feedback(
            root,
            read_only=True,
            store_path=target_ops / "reopen_radar.jsonl",
            graveyard_path=gy_path,
        )
        result["autonomic_feedback_trend"] = fb_report.compounding_metrics.compounding_trend
        result["autonomic_feedback_clusters"] = fb_report.recurring_clusters_found
    except Exception as exc:  # noqa: BLE001
        result["autonomic_feedback_error"] = f"{type(exc).__name__}: {exc}"

    return result


__all__ = [
    "EPISTEMIC_CLOSEOUT_REL",
    "GRAVEYARD_REL",
    "auto_ingest_closeout_memory",
]
