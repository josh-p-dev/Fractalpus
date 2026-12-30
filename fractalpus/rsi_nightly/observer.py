"""Observe stage: harvest day-shift friction from RSI events, receipts, CI logs, and reopen_radar."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.rsi_nightly.models import FrictionSignal, sanitize_text, utc_now_iso
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_PRUNED_DIRS: frozenset[str] = frozenset(
    {".git", ".worktrees", "node_modules", "__pycache__", "pytest_tmp", "tool_spools", ".venv"}
)
_FRICTION_EVENT_MARKERS: tuple[str, ...] = (
    "friction",
    "error",
    "fail",
    "retry",
    "stall",
    "timeout",
    "violation",
    "regression",
    "blocked",
    "scar",
    "churn",
    "spike",
    "drift",
)
_HEALTHY_EVENT_MARKERS: tuple[str, ...] = ("heartbeat", "ok", "passed", "success", "healthy")
_CI_FAIL_STATUSES: frozenset[str] = frozenset({"fail", "failed", "failure", "error", "red", "failing"})
_CI_LOG_FAIL_RE = re.compile(
    r"(?im)\b(FAILED|ERROR|AssertionError|TimeoutError|Traceback \(most recent call last\)|exit code [1-9]\d*)\b"
)


def _rel_display(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _infer_severity(raw_sev: Any, text: str) -> str:
    if isinstance(raw_sev, str) and raw_sev.lower().strip() in {"low", "medium", "high", "critical"}:
        return raw_sev.lower().strip()
    lower = text.lower()
    if any(k in lower for k in ("critical", "secret", "security", "immutable_rail", "corruption")):
        return "critical"
    if any(k in lower for k in ("fail", "regression", "timeout", "violation", "traceback", "error")):
        return "high"
    if any(k in lower for k in ("retry", "stall", "churn", "drift", "warning", "reopen")):
        return "medium"
    return "low"


def _infer_mast_tag(event_or_payload: dict[str, Any], default: str = "MAST-VERIFY") -> str:
    for key in ("mast_tag", "mast_bucket", "mast"):
        val = event_or_payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    payload = event_or_payload.get("payload")
    if isinstance(payload, dict):
        for key in ("mast_tag", "mast_bucket", "mast"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    text = json.dumps(event_or_payload, default=str).lower()
    if any(k in text for k in ("topology", "contract", "schema", "guard", "safety_rail", "hook", "wiring")):
        return "MAST-SPEC"
    if any(k in text for k in ("align", "proxy", "misalign", "prompt", "rubric", "gear_mismatch", "semantic")):
        return "MAST-ALIGN"
    if any(k in text for k in ("ci_failure", "ci failure", "pytest", "ruff")):
        return "ci_failure"
    if "watch_stall" in text or "stall" in text:
        return "watch_stall"
    if "retry" in text:
        return "wasted_retry"
    return default


def _is_friction_event(record: dict[str, Any]) -> bool:
    if record.get("is_friction") is True or record.get("friction") is True:
        return True
    if record.get("mast_tag") or record.get("mast_bucket"):
        return True
    payload = record.get("payload")
    if isinstance(payload, dict):
        if payload.get("mast_tag") or payload.get("error") or payload.get("failed"):
            return True
        status = str(payload.get("status") or payload.get("outcome") or "").lower().strip()
        if status in _CI_FAIL_STATUSES:
            return True
        exit_code = payload.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            return True
    name = str(record.get("event") or record.get("kind") or record.get("type") or "").lower()
    if any(tok in name for tok in _FRICTION_EVENT_MARKERS):
        return True
    status_top = str(record.get("status") or "").lower().strip()
    if status_top in _CI_FAIL_STATUSES:
        return True
    if name and any(tok == name or name.endswith(f".{tok}") for tok in _HEALTHY_EVENT_MARKERS):
        return False
    return False


def _harvest_rsi_events(repo_root: Path, ops_dir: Path) -> tuple[list[FrictionSignal], dict[str, Any]]:
    events_path = ops_dir / "rsi" / "events.jsonl"
    signals: list[FrictionSignal] = []
    scanned = 0
    if not events_path.is_file():
        return signals, {"source": "rsi_events", "found_file": False, "scanned": 0, "signals": 0}
    rel = _rel_display(events_path, repo_root)
    try:
        lines = events_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError as exc:
        return signals, {"source": "rsi_events", "found_file": True, "error": str(exc), "signals": 0}
    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        scanned += 1
        if not _is_friction_event(rec):
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        evt_name = str(rec.get("event") or rec.get("kind") or "rsi_friction")
        summary = str(
            rec.get("summary")
            or payload.get("summary")
            or payload.get("error")
            or payload.get("message")
            or payload.get("detail")
            or evt_name
        )
        mast_tag = _infer_mast_tag(rec)
        family_hint = str(
            rec.get("family_hint")
            or rec.get("family_key")
            or payload.get("family_hint")
            or payload.get("family_key")
            or payload.get("rule")
            or evt_name
        )
        ts = str(rec.get("ts_utc") or rec.get("timestamp") or utc_now_iso())
        sev = _infer_severity(rec.get("severity") or payload.get("severity"), summary)
        signals.append(
            FrictionSignal(
                source="rsi_events",
                mast_tag=mast_tag,
                family_hint=family_hint,
                receipt_path=f"{rel}#L{idx}",
                summary=summary,
                timestamp=ts,
                severity=sev,
                metadata={
                    "event": evt_name,
                    "event_id": rec.get("event_id", ""),
                    "origin_source": rec.get("source", ""),
                },
            )
        )
    return signals, {"source": "rsi_events", "found_file": True, "scanned": scanned, "signals": len(signals)}


def _extract_signals_from_receipt_json(
    data: dict[str, Any],
    rel: str,
) -> list[FrictionSignal]:
    out: list[FrictionSignal] = []
    ts = str(data.get("ts_utc") or data.get("timestamp") or data.get("completed_at") or utc_now_iso())

    # Nested structured friction / errors / regressions arrays
    for list_key in ("friction_items", "friction", "errors", "regressions", "failures"):
        items = data.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str) and item.strip():
                out.append(
                    FrictionSignal(
                        source="ops_receipt",
                        mast_tag="MAST-VERIFY",
                        family_hint=f"receipt:{list_key}",
                        receipt_path=rel,
                        summary=item.strip(),
                        timestamp=ts,
                        severity=_infer_severity(None, item),
                        metadata={"field": list_key},
                    )
                )
            elif isinstance(item, dict):
                summary = str(item.get("summary") or item.get("message") or item.get("error") or list_key)
                out.append(
                    FrictionSignal(
                        source="ops_receipt",
                        mast_tag=_infer_mast_tag(item),
                        family_hint=str(item.get("family_hint") or item.get("family_key") or item.get("rule") or list_key),
                        receipt_path=rel,
                        summary=summary,
                        timestamp=str(item.get("timestamp") or ts),
                        severity=_infer_severity(item.get("severity"), summary),
                        metadata={"field": list_key},
                    )
                )

    # Top-level CI / exit-code failure markers
    ci_block = data.get("ci") if isinstance(data.get("ci"), dict) else data.get("verification")
    status_candidates = [str(data.get("status") or "").lower().strip()]
    exit_code = data.get("exit_code")
    if isinstance(ci_block, dict):
        status_candidates.append(str(ci_block.get("status") or ci_block.get("conclusion") or "").lower().strip())
        if exit_code is None:
            exit_code = ci_block.get("exit_code")
    failed = any(s in _CI_FAIL_STATUSES for s in status_candidates if s) or (
        isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
    )
    if failed and not out:
        summary = str(
            data.get("summary")
            or data.get("error")
            or (ci_block.get("summary") if isinstance(ci_block, dict) else "")
            or f"Receipt failure in {rel}"
        )
        out.append(
            FrictionSignal(
                source="ci_failure_local" if "ci" in rel.lower() else "ops_receipt",
                mast_tag=_infer_mast_tag(data, default="ci_failure"),
                family_hint=str(data.get("family_hint") or data.get("check") or Path(rel).stem),
                receipt_path=rel,
                summary=summary,
                timestamp=ts,
                severity=_infer_severity(data.get("severity"), summary),
                metadata={"exit_code": exit_code},
            )
        )
    return out


def _harvest_ops_receipts_and_ci_logs(
    repo_root: Path,
    ops_dir: Path,
) -> tuple[list[FrictionSignal], dict[str, Any]]:
    signals: list[FrictionSignal] = []
    scanned_json = 0
    scanned_logs = 0
    if not ops_dir.is_dir():
        return signals, {"source": "ops_receipts_and_ci", "found_dir": False, "signals": 0}

    skip_names = {"nightly_roi.jsonl", "fractalpus.json", "fractalpus.local.json", "mission.json"}
    for dirpath, dirnames, filenames in os.walk(ops_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _PRUNED_DIRS)
        cur_dir = Path(dirpath)
        rel_dir = _rel_display(cur_dir, repo_root).lower()
        for fn in sorted(filenames):
            low = fn.lower()
            if low in skip_names or low == "events.jsonl":
                continue
            fpath = cur_dir / fn
            rel = _rel_display(fpath, repo_root)
            if low.endswith(".json") and (
                low == "done.json"
                or "receipt" in low
                or "handoff" in low
                or "ci" in low
                or "ci" in rel_dir
                or "receipts" in rel_dir
                or "shift" in rel_dir
                or "rsi" in rel_dir
            ):
                scanned_json += 1
                try:
                    data = json.loads(fpath.read_text(encoding="utf-8-sig", errors="ignore"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(data, dict):
                    signals.extend(_extract_signals_from_receipt_json(data, rel))
            elif low.endswith(".log") and ("ci" in low or "ci" in rel_dir or "fail" in low):
                scanned_logs += 1
                try:
                    content = fpath.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                matches = [ln.strip() for ln in content.splitlines() if _CI_LOG_FAIL_RE.search(ln)]
                if matches:
                    snippet = sanitize_text(" | ".join(matches[:3]), max_len=360)
                    signals.append(
                        FrictionSignal(
                            source="ci_failure_local",
                            mast_tag="ci_failure",
                            family_hint=f"ci_log:{Path(fn).stem}",
                            receipt_path=rel,
                            summary=snippet,
                            timestamp=utc_now_iso(),
                            severity="high",
                            metadata={"match_count": len(matches)},
                        )
                    )

    return signals, {
        "source": "ops_receipts_and_ci",
        "found_dir": True,
        "scanned_json": scanned_json,
        "scanned_logs": scanned_logs,
        "signals": len(signals),
    }


def _harvest_gh_ci_failures(
    repo_root: Path,
    *,
    gh_runner: Callable[..., Any] | None = None,
) -> tuple[list[FrictionSignal], dict[str, Any]]:
    cmd = [
        "gh",
        "run",
        "list",
        "--status",
        "failure",
        "--limit",
        "20",
        "--json",
        "databaseId,workflowName,displayTitle,headBranch,createdAt,url,conclusion",
    ]
    try:
        if gh_runner is None:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        else:
            proc = gh_runner(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], {"source": "ci_failure_gh", "ok": False, "error": str(exc), "signals": 0}
    if getattr(proc, "returncode", 1) != 0:
        err = sanitize_text(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""), max_len=200)
        return [], {"source": "ci_failure_gh", "ok": False, "error": err, "signals": 0}
    try:
        runs = json.loads(getattr(proc, "stdout", "[]") or "[]")
    except json.JSONDecodeError as exc:
        return [], {"source": "ci_failure_gh", "ok": False, "error": str(exc), "signals": 0}
    if not isinstance(runs, list):
        return [], {"source": "ci_failure_gh", "ok": False, "error": "non_list_response", "signals": 0}

    signals: list[FrictionSignal] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        wf = str(run.get("workflowName") or "ci")
        title = str(run.get("displayTitle") or wf)
        url = str(run.get("url") or f"gh-run:{run.get('databaseId', '')}")
        created = str(run.get("createdAt") or utc_now_iso())
        signals.append(
            FrictionSignal(
                source="ci_failure_gh",
                mast_tag="ci_failure",
                family_hint=f"gh_ci:{wf}",
                receipt_path=url,
                summary=f"CI failure in {wf}: {title}",
                timestamp=created,
                severity="high",
                metadata={
                    "database_id": run.get("databaseId"),
                    "workflow_name": wf,
                    "head_branch": run.get("headBranch", ""),
                    "conclusion": run.get("conclusion", "failure"),
                },
            )
        )
    return signals, {"source": "ci_failure_gh", "ok": True, "signals": len(signals)}


def _harvest_reopen_radar(
    repo_root: Path,
    ops_dir: Path,
) -> tuple[list[FrictionSignal], dict[str, Any]]:
    signals: list[FrictionSignal] = []
    store_path = ops_dir / "reopen_radar.jsonl"
    used_organ = False
    try:
        from fractalpus import reopen_radar

        used_organ = True
        listed = reopen_radar.list_hypotheses(
            repo_root,
            store_path=store_path if store_path.is_file() else None,
            status_filter="reopened_for_trial",
        )
        for hyp in listed.get("hypotheses") or []:
            if not isinstance(hyp, dict):
                continue
            hid = str(hyp.get("hypothesis_id") or "unknown")
            title = str(hyp.get("title") or hid)
            reason = str(hyp.get("proposed_wave_action") or hyp.get("reason_deferred") or title)
            signals.append(
                FrictionSignal(
                    source="reopen_radar",
                    mast_tag="MAST-VERIFY",
                    family_hint=f"reopen_radar:{hid}",
                    receipt_path=_rel_display(store_path, repo_root),
                    summary=f"Reopen radar regression/trigger '{title}': {reason}",
                    timestamp=str(hyp.get("updated_at_utc") or hyp.get("created_at_utc") or utc_now_iso()),
                    severity="high",
                    metadata={
                        "hypothesis_id": hid,
                        "tags": list(hyp.get("tags") or []),
                        "affected_globs": list(hyp.get("affected_globs") or []),
                    },
                )
            )
        chals = reopen_radar.challenges(
            repo_root,
            store_path=store_path if store_path.is_file() else None,
        )
        for alert in chals.get("alerts") or []:
            if not isinstance(alert, dict):
                continue
            hid = str(alert.get("hypothesis_id") or "alert")
            msg = str(alert.get("message") or alert.get("summary") or f"Active reopen alert for {hid}")
            signals.append(
                FrictionSignal(
                    source="reopen_radar",
                    mast_tag="MAST-VERIFY",
                    family_hint=f"reopen_radar:{hid}",
                    receipt_path=_rel_display(store_path, repo_root),
                    summary=msg,
                    timestamp=str(alert.get("created_at_utc") or utc_now_iso()),
                    severity="medium",
                    metadata={"alert": True, "hypothesis_id": hid},
                )
            )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        # Fail open to direct JSONL read if organ import/call fails.
        if store_path.is_file():
            try:
                for idx, raw in enumerate(store_path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
                    if not raw.strip():
                        continue
                    rec = json.loads(raw)
                    if isinstance(rec, dict) and rec.get("status") == "reopened_for_trial":
                        hid = str(rec.get("hypothesis_id") or f"hyp_{idx}")
                        signals.append(
                            FrictionSignal(
                                source="reopen_radar",
                                mast_tag="MAST-VERIFY",
                                family_hint=f"reopen_radar:{hid}",
                                receipt_path=f"{_rel_display(store_path, repo_root)}#L{idx}",
                                summary=str(rec.get("title") or hid),
                                timestamp=str(rec.get("updated_at_utc") or utc_now_iso()),
                                severity="high",
                                metadata={"hypothesis_id": hid, "fallback_read": True},
                            )
                        )
            except (OSError, json.JSONDecodeError):
                pass
        return signals, {
            "source": "reopen_radar",
            "used_organ": used_organ,
            "fallback_error": str(exc),
            "signals": len(signals),
        }

    return signals, {"source": "reopen_radar", "used_organ": used_organ, "signals": len(signals)}


def harvest_friction_signals(
    repo_root: Path,
    *,
    ops_dir: Path | None = None,
    include_gh_ci: bool = False,
    gh_runner: Callable[..., Any] | None = None,
) -> tuple[list[FrictionSignal], list[dict[str, Any]]]:
    """Collect and deduplicate day-shift friction signals across all configured observers."""
    root = Path(repo_root).resolve()
    eff_ops = Path(ops_dir).resolve() if ops_dir is not None else (root / ".ops")

    collected: list[FrictionSignal] = []
    receipts: list[dict[str, Any]] = []

    evt_sigs, evt_rec = _harvest_rsi_events(root, eff_ops)
    collected.extend(evt_sigs)
    receipts.append(evt_rec)

    ops_sigs, ops_rec = _harvest_ops_receipts_and_ci_logs(root, eff_ops)
    collected.extend(ops_sigs)
    receipts.append(ops_rec)

    rr_sigs, rr_rec = _harvest_reopen_radar(root, eff_ops)
    collected.extend(rr_sigs)
    receipts.append(rr_rec)

    if include_gh_ci or gh_runner is not None:
        gh_sigs, gh_rec = _harvest_gh_ci_failures(root, gh_runner=gh_runner)
        collected.extend(gh_sigs)
        receipts.append(gh_rec)

    seen_fps: set[str] = set()
    unique: list[FrictionSignal] = []
    for sig in sorted(collected, key=lambda s: (s.timestamp, s.source, s.family_hint, s.receipt_path)):
        fp = sig.fingerprint()
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        unique.append(sig)
    return unique, receipts
