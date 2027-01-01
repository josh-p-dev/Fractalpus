"""Context-first 75%/85% prewarm-to-rotation lossless stress verifier.

Verifies that real ``handoff_prewarm`` cache/index artifacts
(``SHIFT_HANDOFF.json``, ``SHIFT_HANDOFF.md``, and
``SHIFT_HANDOFF_INDEX.json``) remain lossless, digest-verified, and
lock-idempotent across YELLOW (75% -> milestone 70) to RED (85% -> milestone 80)
transitions and concurrent/repeated milestone invocations.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.consolidation import handoff_prewarm

SCHEMA_REPORT = "handoff_stress_report/v1"
YELLOW_CONTEXT_PCT = 75.0
RED_CONTEXT_PCT = 85.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> Path:
    """Atomically write ``payload`` as UTF-8 JSON using mkstemp + fsync + replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _normalize_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _collect_state_from_payload(payload: dict[str, Any]) -> dict[str, set[str]]:
    """Extract normalized task_ids, active_issues, and pinned_context sets."""
    sources: list[dict[str, Any]] = [payload]
    for nested_key in ("state", "handoff_state", "s0"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            sources.append(nested)

    task_ids: set[str] = set()
    active_issues: set[str] = set()
    pinned_context: set[str] = set()

    for src in sources:
        task_ids.update(_normalize_str_list(src.get("task_ids")))
        active_issues.update(_normalize_str_list(src.get("active_issues")))
        pinned_context.update(_normalize_str_list(src.get("pinned_context")))

    return {
        "task_ids": task_ids,
        "active_issues": active_issues,
        "pinned_context": pinned_context,
    }


def _verify_index_digests(cache_dir: Path) -> tuple[bool, dict[str, Any], list[dict[str, str]]]:
    """Verify SHA-256 digests of indexed handoff artifacts against SHIFT_HANDOFF_INDEX.json."""
    index_path = cache_dir / "SHIFT_HANDOFF_INDEX.json"
    mismatched: list[dict[str, str]] = []
    checks: dict[str, Any] = {}

    if not index_path.is_file():
        return (
            False,
            {"index": False},
            [{"artifact": "index", "path": str(index_path), "reason": "missing_index"}],
        )

    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return (
            False,
            {"index": False},
            [{"artifact": "index", "path": str(index_path), "reason": f"corrupt_index:{exc}"}],
        )

    artifacts = index_data.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        return (
            False,
            {"index": True, "artifacts": False},
            [{"artifact": "artifacts", "path": str(index_path), "reason": "missing_artifacts_map"}],
        )

    all_ok = True
    for name, meta in sorted(artifacts.items()):
        if not isinstance(meta, dict):
            all_ok = False
            checks[name] = {"ok": False, "reason": "invalid_metadata"}
            mismatched.append({"artifact": name, "path": "", "reason": "invalid_metadata"})
            continue

        raw_path = str(meta.get("path") or "")
        expected_sha = str(meta.get("sha256") or "")
        artifact_path = Path(raw_path) if raw_path else cache_dir / name
        if not artifact_path.is_file():
            all_ok = False
            checks[name] = {"ok": False, "reason": "missing_file", "path": str(artifact_path)}
            mismatched.append({"artifact": name, "path": str(artifact_path), "reason": "missing_file"})
            continue
        if not expected_sha:
            all_ok = False
            checks[name] = {"ok": False, "reason": "missing_expected_sha256", "path": str(artifact_path)}
            mismatched.append({"artifact": name, "path": str(artifact_path), "reason": "missing_expected_sha256"})
            continue

        actual_sha = _sha256_file(artifact_path)
        if actual_sha != expected_sha:
            all_ok = False
            checks[name] = {
                "ok": False,
                "reason": "sha256_mismatch",
                "expected": expected_sha,
                "actual": actual_sha,
                "path": str(artifact_path),
            }
            mismatched.append(
                {
                    "artifact": name,
                    "path": str(artifact_path),
                    "reason": "sha256_mismatch",
                    "expected": expected_sha,
                    "actual": actual_sha,
                }
            )
        else:
            checks[name] = {"ok": True, "sha256": actual_sha, "path": str(artifact_path)}

    return all_ok, checks, mismatched


@dataclass
class HandoffStressReport:
    """JSON-serializable verification receipt for handoff prewarm-to-rotation stress tests."""

    schema_version: str = SCHEMA_REPORT
    ok: bool = False
    verification_tier: str = "unit_verified"
    conversation_id: str = ""
    cache_dir: str = ""
    generated_utc: str = field(default_factory=_utc_now)
    digests_ok: bool = False
    digest_checks: dict[str, Any] = field(default_factory=dict)
    mismatched_artifacts: list[dict[str, str]] = field(default_factory=list)
    state_ok: bool = True
    missing_state: dict[str, list[str]] = field(default_factory=dict)
    lock_idempotency: dict[str, Any] = field(default_factory=dict)
    concurrent_trials: list[dict[str, Any]] = field(default_factory=list)
    report_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_handoff_lossless(
    ws_root: Path,
    cid: str,
    *,
    expected_state: dict[str, Any] | None = None,
    lock_idempotency: dict[str, Any] | None = None,
    concurrent_trials: list[dict[str, Any]] | None = None,
    report_path: Path | None = None,
) -> HandoffStressReport:
    """Verify integrity and lossless state preservation of a prewarmed handoff cache."""
    ws = Path(ws_root).resolve()
    clean_cid = str(cid or "").strip()
    cache_dir = handoff_prewarm.handoff_cache_dir(ws, clean_cid)

    digests_ok, digest_checks, mismatched = _verify_index_digests(cache_dir)

    missing_state: dict[str, list[str]] = {}
    state_ok = True
    if expected_state is not None:
        json_path = cache_dir / "SHIFT_HANDOFF.json"
        if not json_path.is_file():
            state_ok = False
            for key in ("task_ids", "active_issues", "pinned_context"):
                items = sorted(set(_normalize_str_list(expected_state.get(key))))
                if items:
                    missing_state[key] = items
        else:
            try:
                handoff_data = json.loads(json_path.read_text(encoding="utf-8-sig"))
                if not isinstance(handoff_data, dict):
                    handoff_data = {}
            except (OSError, json.JSONDecodeError):
                handoff_data = {}
                state_ok = False

            actual_state = _collect_state_from_payload(handoff_data)
            for key in ("task_ids", "active_issues", "pinned_context"):
                expected_items = sorted(set(_normalize_str_list(expected_state.get(key))))
                if not expected_items:
                    continue
                missing = [item for item in expected_items if item not in actual_state[key]]
                if missing:
                    state_ok = False
                    missing_state[key] = missing

    lock_summary = dict(lock_idempotency) if lock_idempotency is not None else {}
    lock_ok = bool(lock_summary.get("ok", True))

    report = HandoffStressReport(
        ok=bool(digests_ok and state_ok and lock_ok),
        verification_tier="unit_verified",
        conversation_id=clean_cid,
        cache_dir=str(cache_dir),
        digests_ok=digests_ok,
        digest_checks=digest_checks,
        mismatched_artifacts=mismatched,
        state_ok=state_ok,
        missing_state=missing_state,
        lock_idempotency=lock_summary,
        concurrent_trials=list(concurrent_trials or []),
        report_path=str(report_path) if report_path is not None else None,
    )

    if report_path is not None:
        written = _atomic_write_json(Path(report_path), report.to_dict())
        report.report_path = str(written)

    return report


def run_handoff_stress_verifier(
    ws_root: Path,
    cid: str,
    *,
    expected_state: dict[str, Any] | None = None,
    step_index: int = 1,
    trials: int = 4,
    concurrency: int | None = None,
    report_path: Path | None = None,
) -> HandoffStressReport:
    """Exercise 75% -> 85% prewarm transitions and concurrent duplicate milestone calls.

    Writes the resulting ``HandoffStressReport`` atomically when ``report_path`` is
    provided, or to ``<cache_dir>/HANDOFF_STRESS_REPORT.json`` by default.
    """
    ws = Path(ws_root).resolve()
    clean_cid = str(cid or "").strip()
    cache_dir = handoff_prewarm.handoff_cache_dir(ws, clean_cid)
    target_report = Path(report_path) if report_path is not None else cache_dir / "HANDOFF_STRESS_REPORT.json"

    trial_results: list[dict[str, Any]] = []
    md_path = cache_dir / "SHIFT_HANDOFF.md"
    json_path = cache_dir / "SHIFT_HANDOFF.json"

    # 1. Transition YELLOW (75% -> milestone 70)
    yellow_res = handoff_prewarm.run_prewarm_sync(
        ws,
        clean_cid,
        context_pct=YELLOW_CONTEXT_PCT,
        step_index=step_index,
    )
    trial_results.append({"phase": "yellow_75", "result": yellow_res})

    # Snapshot digests after initial YELLOW prewarm
    before_dups = {
        "md": _sha256_file(md_path) if md_path.is_file() else "",
        "json": _sha256_file(json_path) if json_path.is_file() else "",
    }

    # 2. Concurrent duplicate milestone triggers within YELLOW bucket (75%..79%)
    worker_count = concurrency if concurrency is not None else max(1, int(trials))
    dup_statuses: list[str] = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [
            pool.submit(
                handoff_prewarm.run_prewarm_sync,
                ws,
                clean_cid,
                context_pct=min(79.9, YELLOW_CONTEXT_PCT + (i * 0.1)),
                step_index=step_index,
            )
            for i in range(max(1, int(trials)))
        ]
        for fut in as_completed(futures):
            res = fut.result()
            status = str(res.get("status") or "")
            dup_statuses.append(status)
            trial_results.append({"phase": "yellow_duplicate", "status": status, "ok": bool(res.get("ok"))})

    after_dups = {
        "md": _sha256_file(md_path) if md_path.is_file() else "",
        "json": _sha256_file(json_path) if json_path.is_file() else "",
    }

    # 3. Transition RED (85% -> milestone 80)
    red_res = handoff_prewarm.run_prewarm_sync(
        ws,
        clean_cid,
        context_pct=RED_CONTEXT_PCT,
        step_index=step_index,
    )
    trial_results.append({"phase": "red_85", "result": red_res})

    dups_all_skipped = bool(dup_statuses) and all(s == "skipped_already_prewarmed" for s in dup_statuses)
    bytes_unchanged = bool(before_dups["md"] and before_dups["json"]) and (before_dups == after_dups)
    lock_summary = {
        "ok": bool(dups_all_skipped and bytes_unchanged),
        "duplicate_count": len(dup_statuses),
        "all_skipped_already_prewarmed": dups_all_skipped,
        "artifacts_unchanged_during_duplicates": bytes_unchanged,
        "before_sha256": before_dups,
        "after_sha256": after_dups,
    }

    return verify_handoff_lossless(
        ws,
        clean_cid,
        expected_state=expected_state,
        lock_idempotency=lock_summary,
        concurrent_trials=trial_results,
        report_path=target_report,
    )
