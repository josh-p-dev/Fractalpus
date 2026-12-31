"""Autonomous Roadmap Track-Layer & Continuous Backlog Replenishment Engine.

Computes real-time GitHub board runway against a configurable low-water mark
(zero invented hard ceilings), harvests falsifiable candidate tracks from live
organism signals, deduplicates strictly against open AND recently closed issues,
scrubs every title/body through Bucket-A public airgap rules, and emits
ready-to-mint Epic + Sub-Issue plans (dry-run by default; native sub-issue
linking on ``--apply``).

Issue: #4440 (Epic #4428).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any

from ._common import _facade_attr, resolve_repo, run_gh
from .intake_guard import (
    _normalize_title,
    _tokenize,
    guard_outgoing_payload,
    scrub_payload,
)
from .lifecycle import is_container_issue
from .subissues import _get_issue_node, link_subissue

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}


SCHEMA_VERSION = "1.0"
DEFAULT_LOW_WATER_MARK = 15
DEFAULT_CLOSED_LIMIT = 100
DEFAULT_HARVESTER_TIMEOUT_S = 3.0
DEFAULT_SIGNAL_SOURCES: tuple[str, ...] = (
    "organ_wiring",
    "reopen_radar",
    "graveyard",
    "architect",
    "mission",
)
FAST_SIGNAL_SOURCES: tuple[str, ...] = (
    "reopen_radar",
    "graveyard",
    "mission",
)
_MISSION_NON_ACTIONABLE_KEYS: frozenset[str] = frozenset(
    {
        "motto",
        "tagline",
        "slogan",
        "mantra",
        "quote",
        "author",
        "owner",
        "updated_at",
        "updated_utc",
        "created_at",
        "created_utc",
        "version",
        "schema_version",
        "id",
        "mission_id",
        "status",
        "scope_repo",
        "superseded_by",
    }
)

# Extra Bucket-A public airgap patterns beyond intake_guard S0 rules.
_EXTRA_BUCKET_A_REDACT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "win_drive_abs_path",
        re.compile(r"\b[A-Za-z]:\\(?:[^\s\"'`<>|]+\\)*[^\s\"'`<>|]*"),
        "<REPO_PATH>",
    ),
    (
        "win_drive_slash_path",
        re.compile(r"\b[A-Za-z]:/(?:[^\s\"'`<>|]+/)*[^\s\"'`<>|]*"),
        "<REPO_PATH>",
    ),
    (
        "unix_user_abs_path",
        re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'`<>|]+"),
        "<USER_HOME>",
    ),
)

_BUCKET_A_REJECT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_prompt_level_contract", re.compile(r"(?i)##\s*Level\s+Contract\b")),
    ("private_prompt_user_request_tag", re.compile(r"(?i)</?USER_REQUEST>")),
    ("private_prompt_system_message_tag", re.compile(r"(?i)</?SYSTEM_MESSAGE>")),
    ("private_prompt_conversation_id", re.compile(r"(?i)\bConversation\s+ID\s*:\s*[0-9a-f-]{16,}")),
    ("private_prompt_parent_cid", re.compile(r"(?i)\bParent\s+L\d\s+CID\s*:\s*[0-9a-f-]{16,}")),
)

_SECRET_REDACTION_CATEGORIES: frozenset[str] = frozenset(
    {
        "private_key_block",
        "openai_sk",
        "google_aiza",
        "github_pat",
        "github_ghp",
        "github_token",
        "slack_xox",
        "aws_access_key",
        "bearer_token",
        "private_ssh_material",
        "private_capture_path",
    }
)

_PRIORITY_RANK: dict[str, int] = {
    "priority:P0": 0,
    "priority:P1": 1,
    "priority:P2": 2,
}


def _require_finite_timeout(value: float, name: str = "timeout_s") -> float:
    """Validate that a timeout value is a finite number (rejecting bool, NaN, Inf)."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite float, got bool")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite float, got {value!r}")
    return fval


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _candidate_fingerprint(signal_source: str, normalized_key: str) -> str:
    raw = f"{signal_source.strip().lower()}|{normalized_key.strip().lower()}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _extract_label_names(issue: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for lb in issue.get("labels") or []:
        if isinstance(lb, Mapping) and lb.get("name"):
            names.add(str(lb["name"]).strip().lower())
        elif isinstance(lb, str) and lb.strip():
            names.add(lb.strip().lower())
    return names


def _resolve_repo_root(explicit: str | pathlib.Path | None = None) -> pathlib.Path:
    if explicit:
        return pathlib.Path(explicit).resolve()
    return pathlib.Path.cwd().resolve()


def _resolve_ops_dir(
    repo_root: pathlib.Path,
    explicit: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve ``.ops`` directory, reading the main checkout's ``.ops`` if in a worktree."""
    if explicit:
        return pathlib.Path(explicit).resolve()
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return pathlib.Path(env_ops).resolve()
    local_ops = repo_root / ".ops"
    marker_files = ("MISSION.json", "reopen_radar.jsonl", "graveyard.jsonl", "graveyard_scars_index.json")
    if local_ops.is_dir() and any((local_ops / name).is_file() for name in marker_files):
        return local_ops
    # Worktree fallback: inspect git common dir to locate the primary checkout's .ops read-only.
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_dir = pathlib.Path(proc.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = (repo_root / common_dir).resolve()
            main_ops = common_dir.parent / ".ops"
            if main_ops.is_dir():
                return main_ops
    except (OSError, subprocess.SubprocessError):
        pass
    return local_ops


def _read_config_low_water_mark(ops_dir: pathlib.Path) -> int:
    """Read optional ``board.low_water_mark`` from ``.ops/fractalpus.json`` (default 15)."""
    cfg_path = ops_dir / "fractalpus.json"
    if not cfg_path.is_file():
        return DEFAULT_LOW_WATER_MARK
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return DEFAULT_LOW_WATER_MARK
    if not isinstance(raw, Mapping):
        return DEFAULT_LOW_WATER_MARK
    board_cfg = raw.get("board")
    if isinstance(board_cfg, Mapping) and board_cfg.get("low_water_mark") is not None:
        try:
            val = int(board_cfg["low_water_mark"])
            if val >= 0:
                return val
        except (TypeError, ValueError):
            pass
    return DEFAULT_LOW_WATER_MARK


def scrub_proposal_bucket_a(title: str, body: str) -> dict[str, Any]:
    """Scrub and validate a drafted issue title/body against Bucket-A public airgap rules.

    Reports only rule category names in ``redactions`` / ``rejected_reasons`` — never
    raw matched secrets, local usernames, or absolute paths.
    """
    raw_title = str(title or "")
    raw_body = str(body or "")

    rejected_reasons: list[str] = []
    combined = f"{raw_title}\n{raw_body}"
    for rule_name, pattern in _BUCKET_A_REJECT_RULES:
        if pattern.search(combined):
            rejected_reasons.append(rule_name)

    base = scrub_payload(raw_title, raw_body)
    redactions: list[str] = list(base.redactions)
    clean_title = base.title
    clean_body = base.body

    for rule_name, pattern, replacement in _EXTRA_BUCKET_A_REDACT_RULES:
        new_title, ct = pattern.subn(replacement, clean_title)
        new_body, cb = pattern.subn(replacement, clean_body)
        if ct > 0 or cb > 0:
            if rule_name not in redactions:
                redactions.append(rule_name)
            clean_title = new_title
            clean_body = new_body

    # Reject if any raw secret / credential / private vault material appeared.
    secret_hits = [r for r in redactions if r in _SECRET_REDACTION_CATEGORIES]
    if secret_hits:
        rejected_reasons.extend(f"secret:{hit}" for hit in secret_hits)

    # Re-run intake_guard after scrubbing (fail-closed check on final payload).
    post_check = guard_outgoing_payload(
        title=clean_title,
        body=clean_body,
        action="replenish",
        block_on_violation=False,
    )
    if post_check.redactions:
        for r in post_check.redactions:
            if r not in redactions:
                redactions.append(r)
            if r in _SECRET_REDACTION_CATEGORIES:
                tag = f"secret:{r}"
                if tag not in rejected_reasons:
                    rejected_reasons.append(tag)
        clean_title = post_check.title
        clean_body = post_check.body

    clean_title = " ".join(clean_title.split()).strip()
    if not clean_title:
        rejected_reasons.append("empty_title")

    unique_redactions = tuple(dict.fromkeys(redactions))
    unique_rejected = tuple(dict.fromkeys(rejected_reasons))
    return {
        "title": clean_title,
        "body": clean_body,
        "clean": len(unique_rejected) == 0,
        "changed": (clean_title != raw_title) or (clean_body != raw_body),
        "redactions": list(unique_redactions),
        "rejected_reasons": list(unique_rejected),
    }


def compute_backlog_runway(
    open_issues: Sequence[Mapping[str, Any]],
    *,
    low_water_mark: int = DEFAULT_LOW_WATER_MARK,
    repo: str = "",
) -> dict[str, Any]:
    """Compute real-time backlog runway metrics from open GitHub issues."""
    lwm = max(0, int(low_water_mark))
    ready_count = 0
    ready_labeled_count = 0
    in_progress_count = 0
    epics_open = 0
    decisions_open = 0
    blocked_count = 0
    open_total = 0

    for issue in open_issues:
        if not isinstance(issue, Mapping) or "pull_request" in issue:
            continue
        open_total += 1
        lbs = _extract_label_names(issue)
        if is_container_issue(lbs):
            epics_open += 1
        elif "type:decision" in lbs or "status:blocked-decision" in lbs:
            decisions_open += 1
        elif "status:in-progress" in lbs or "status:in-review" in lbs:
            in_progress_count += 1
        elif (
            "status:blocked" in lbs
            or "status:blocked-compute" in lbs
            or "status:blocked-gpu" in lbs
        ):
            blocked_count += 1
        else:
            ready_count += 1
            if "status:ready" in lbs:
                ready_labeled_count += 1

    deficit = max(0, lwm - ready_count)
    return {
        "repo": repo,
        "open_total": open_total,
        "ready_count": ready_count,
        "ready_labeled_count": ready_labeled_count,
        "in_progress_count": in_progress_count,
        "epics_open": epics_open,
        "decisions_open": decisions_open,
        "blocked_count": blocked_count,
        "low_water_mark": lwm,
        "deficit": deficit,
        "needs_replenishment": deficit > 0,
    }


def _relative_repo_label(raw_path: str, repo_root: pathlib.Path) -> str:
    """Normalize a file path to a relative POSIX path with no machine-local prefixes."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    norm = text.replace("\\", "/")
    root_norm = str(repo_root).replace("\\", "/").rstrip("/")
    if root_norm and norm.lower().startswith(root_norm.lower() + "/"):
        return norm[len(root_norm) + 1 :]
    if re.match(r"^[A-Za-z]:/", norm) or norm.startswith(("/Users/", "/home/")):
        parts = [p for p in norm.split("/") if p]
        return "/".join(parts[-3:]) if len(parts) >= 3 else norm.rsplit("/", 1)[-1]
    return norm.lstrip("./")


def _make_candidate(
    *,
    signal_source: str,
    key: str,
    title: str,
    summary: str,
    live_verification: str,
    labels: Sequence[str],
    priority: str = "priority:P1",
    owned_paths: Sequence[str] = (),
    epic_hint: int | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    fp = _candidate_fingerprint(signal_source, key)
    rel_paths = [p for p in owned_paths if p]
    body_lines = [
        f"<!-- fractalpus:roadmap-track fingerprint={fp} source={signal_source} -->",
        "",
        "## Context & Signal",
        f"- **Signal source:** `{signal_source}`",
        f"- **Track key:** `{key}`",
        f"- **Summary:** {summary}",
    ]
    if rel_paths:
        body_lines.append(f"- **Scoped paths:** {', '.join(f'`{p}`' for p in rel_paths[:6])}")
    if evidence:
        for ek, ev in list(evidence.items())[:5]:
            if ev is not None and str(ev).strip():
                body_lines.append(f"- **{ek}:** `{ev}`")
    body_lines.extend(
        [
            "",
            "## Falsifiable Live Verification",
            f"- {live_verification}",
            "",
            "## Acceptance Criteria",
            "- Root-cause fix with zero unrelated edits.",
            "- Targeted unit/behavioral tests and `ruff check` pass.",
            "- `python scripts/check_organ_wiring.py --json` reports zero new findings.",
        ]
    )
    all_labels = list(dict.fromkeys([*labels, priority, "status:ready"]))
    return {
        "fingerprint": fp,
        "signal_source": signal_source,
        "track_key": key,
        "title": title,
        "body": "\n".join(body_lines),
        "labels": all_labels,
        "priority": priority,
        "live_verification": live_verification,
        "owned_paths": rel_paths,
        "parent_epic": epic_hint if (epic_hint and epic_hint > 0) else None,
        "evidence": dict(evidence or {}),
    }


def harvest_organ_wiring_signals(
    repo_root: pathlib.Path,
    *,
    runner: Callable[[list[str]], str] | None = None,
    timeout_s: float = DEFAULT_HARVESTER_TIMEOUT_S,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Harvest unwired / dormant organ gaps from ``scripts/check_organ_wiring.py --json``."""
    timeout_s = _require_finite_timeout(timeout_s, "timeout_s")
    script_path = repo_root / "scripts" / "check_organ_wiring.py"
    if runner is None and not script_path.is_file():
        return [], {"status": "skipped", "reason": "check_organ_wiring_missing", "count": 0}
    try:
        if runner is not None:
            raw = runner([sys.executable, str(script_path), "--json"])
        else:
            proc = subprocess.run(
                [sys.executable, str(script_path), "--json"],
                cwd=str(repo_root),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_s,
                **windows_silent_subprocess_kwargs(),
            )
            raw = proc.stdout or ""
            if not raw.strip():
                return [], {
                    "status": "degraded",
                    "reason": f"empty_output_rc_{proc.returncode}",
                    "count": 0,
                }
        data = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return [], {"status": "degraded", "reason": type(exc).__name__, "count": 0}

    if not isinstance(data, Mapping):
        return [], {"status": "degraded", "reason": "unexpected_json_shape", "count": 0}

    raw_findings: list[Any] = []
    for key in ("findings", "violations", "unwired", "dormant", "integration_gaps"):
        val = data.get(key)
        if isinstance(val, list):
            raw_findings.extend(val)

    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in raw_findings:
        if isinstance(item, str):
            target = _relative_repo_label(item, repo_root)
            rule = "unwired_organ"
            detail = f"Organ `{target}` flagged by check_organ_wiring.py."
        elif isinstance(item, Mapping):
            target = _relative_repo_label(
                str(item.get("path") or item.get("file") or item.get("module") or item.get("organ_id") or ""),
                repo_root,
            )
            rule = str(item.get("rule") or item.get("kind") or item.get("classification") or "wiring_gap").strip()
            detail = str(item.get("message") or item.get("reason") or f"Organ `{target}` flagged ({rule}).").strip()
        else:
            continue
        if not target:
            continue
        dedup_key = f"{rule}:{target}".lower()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        stem = pathlib.PurePosixPath(target).stem or target
        candidates.append(
            _make_candidate(
                signal_source="organ_wiring",
                key=dedup_key,
                title=f"[Wiring] Wire or activate `{stem}` ({rule})",
                summary=detail[:240],
                live_verification=(
                    f"Run `python scripts/check_organ_wiring.py --json` and verify zero findings "
                    f"for `{target}`."
                ),
                labels=["type:feature", "level:L3"],
                priority="priority:P1",
                owned_paths=[target],
                evidence={"rule": rule, "target": target},
            )
        )
    return candidates, {"status": "ok", "count": len(candidates), "raw_findings": len(raw_findings)}


def harvest_reopen_radar_signals(
    repo_root: pathlib.Path,
    *,
    ops_dir: pathlib.Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Harvest reopened themes and deferred ideas from Reopen Radar."""
    eff_ops = ops_dir or (repo_root / ".ops")
    store_path = eff_ops / "reopen_radar.jsonl"
    if not store_path.is_file():
        return [], {"status": "skipped", "reason": "reopen_radar_missing", "count": 0}

    records_by_id: dict[str, dict[str, Any]] = {}
    parse_errors = 0
    try:
        from fractalpus.reopen_radar.registry import ReopenRadarRegistry

        reg = ReopenRadarRegistry(store_path=store_path, repo_root=eff_ops.parent)
        for hyp in reg.list_all():
            records_by_id[hyp.hypothesis_id] = hyp.to_dict()
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        # Pure-stdlib JSONL event replay fallback.
        try:
            for line in store_path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    parse_errors += 1
                    continue
                if not isinstance(row, Mapping):
                    continue
                rec = row.get("record") if isinstance(row.get("record"), Mapping) else row
                hid = str(rec.get("hypothesis_id") or rec.get("id") or "").strip()
                if hid:
                    records_by_id[hid] = dict(rec)
        except OSError as exc:
            return [], {"status": "degraded", "reason": type(exc).__name__, "count": 0}

    candidates: list[dict[str, Any]] = []
    reopened_count = 0
    dormant_count = 0
    for hid, rec in records_by_id.items():
        status = str(rec.get("status") or "").strip().lower()
        if status in {"retired", "dismissed"}:
            continue
        title_raw = str(rec.get("title") or rec.get("summary") or hid).strip()
        desc = str(rec.get("description") or rec.get("rationale") or "").strip()
        if not title_raw:
            continue
        if status == "reopened_for_trial":
            reopened_count += 1
            priority = "priority:P0"
            prefix = "[Reopen Radar]"
        else:
            dormant_count += 1
            priority = "priority:P2"
            prefix = "[Deferred Idea]"
        conditions = rec.get("conditions") or []
        cond_text = ""
        if isinstance(conditions, list) and conditions:
            first_c = conditions[0]
            if isinstance(first_c, Mapping):
                cond_text = (
                    f"{first_c.get('metric_key', '')} "
                    f"{first_c.get('operator', '')} "
                    f"{first_c.get('threshold', '')}"
                ).strip()
        candidates.append(
            _make_candidate(
                signal_source="reopen_radar",
                key=f"{status}:{hid}",
                title=f"{prefix} {title_raw[:90]}",
                summary=(desc or f"Reopen Radar hypothesis `{hid}` (status={status}).")[:240],
                live_verification=(
                    f"Evaluate Reopen Radar hypothesis `{hid}` against live telemetry "
                    + (f"(trigger: `{cond_text}`)" if cond_text else "(confirm trigger receipt)")
                    + " and verify end-to-end behavior."
                ),
                labels=["type:feature", "level:L3"],
                priority=priority,
                evidence={"hypothesis_id": hid, "status": status, "trigger": cond_text or None},
            )
        )
    return candidates, {
        "status": "ok",
        "count": len(candidates),
        "reopened_count": reopened_count,
        "dormant_count": dormant_count,
        "parse_errors": parse_errors,
    }


def harvest_graveyard_signals(
    repo_root: pathlib.Path,
    *,
    ops_dir: pathlib.Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Harvest active verified scars from ``.ops/graveyard_scars_index.json`` / ``graveyard.jsonl``."""
    eff_ops = ops_dir or (repo_root / ".ops")
    index_path = eff_ops / "graveyard_scars_index.json"
    jsonl_path = eff_ops / "graveyard.jsonl"
    if not index_path.is_file() and not jsonl_path.is_file():
        return [], {"status": "skipped", "reason": "graveyard_missing", "count": 0}

    scars_by_id: dict[str, dict[str, Any]] = {}
    if index_path.is_file():
        try:
            raw_idx = json.loads(index_path.read_text(encoding="utf-8-sig"))
            raw_scars = raw_idx.get("scars") if isinstance(raw_idx, Mapping) else None
            if isinstance(raw_scars, list):
                for entry in raw_scars:
                    if isinstance(entry, Mapping):
                        sid = str(entry.get("scar_id") or entry.get("id") or entry.get("fingerprint") or "").strip()
                        if sid:
                            scars_by_id[sid] = dict(entry)
            elif isinstance(raw_scars, Mapping):
                for k, entry in raw_scars.items():
                    if isinstance(entry, Mapping):
                        sid = str(entry.get("scar_id") or entry.get("id") or k).strip()
                        scars_by_id[sid] = dict(entry)
        except (OSError, ValueError, TypeError):
            pass

    if jsonl_path.is_file():
        try:
            for line in jsonl_path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, Mapping):
                    continue
                sid = str(entry.get("scar_id") or entry.get("id") or entry.get("fingerprint") or "").strip()
                if sid:
                    scars_by_id[sid] = dict(entry)
        except OSError:
            pass

    candidates: list[dict[str, Any]] = []
    skipped_inactive = 0
    skipped_zero_firing = 0
    for sid, scar in scars_by_id.items():
        if scar.get("superseded_by"):
            skipped_inactive += 1
            continue
        if scar.get("active") is False or scar.get("resolved") is True:
            skipped_inactive += 1
            continue
        state = str(scar.get("state") or scar.get("status") or "").strip().lower()
        if state in {"retired", "resolved", "superseded", "inactive"}:
            skipped_inactive += 1
            continue
        title_raw = str(scar.get("title") or scar.get("symptom") or "").strip()
        if not title_raw:
            continue
        do_instead = str(scar.get("do_instead") or scar.get("antibody_advice") or "").strip()
        sev = str(scar.get("severity") or "").strip().upper()
        firing_count = scar.get("firing_count")
        if firing_count is None:
            firing_count = scar.get("hit_count")
        try:
            firing_num = int(firing_count) if firing_count is not None else 0
        except (TypeError, ValueError):
            firing_num = 0
        if firing_num <= 0:
            skipped_zero_firing += 1
            continue
        if sev in {"P0", "CRITICAL", "HIGH"} or firing_num >= 3:
            priority = "priority:P1"
        else:
            priority = "priority:P2"
        file_line = _relative_repo_label(str(scar.get("file_line") or ""), repo_root)
        owned_raw = scar.get("owned_globs") or scar.get("globs") or []
        owned = [
            _relative_repo_label(str(g), repo_root)
            for g in (owned_raw if isinstance(owned_raw, list) else [])
            if str(g).strip()
        ]
        if file_line and file_line.split(":", 1)[0] not in owned:
            owned.insert(0, file_line.split(":", 1)[0])
        candidates.append(
            _make_candidate(
                signal_source="graveyard",
                key=f"scar:{sid}",
                title=f"[Graveyard Gate] Prevent regression: {title_raw[:80]}",
                summary=(do_instead or str(scar.get("symptom") or title_raw))[:240],
                live_verification=(
                    f"Add a behavioral regression test covering scar `{sid}` and confirm "
                    f"the failing symptom no longer reproduces."
                ),
                labels=["type:bug", "level:L3"],
                priority=priority,
                owned_paths=owned[:4],
                evidence={"scar_id": sid, "severity": sev or None, "firing_count": firing_num},
            )
        )
    return candidates, {
        "status": "ok",
        "count": len(candidates),
        "skipped_inactive": skipped_inactive,
        "skipped_zero_firing": skipped_zero_firing,
    }


def harvest_architect_signals(
    repo_root: pathlib.Path,
    *,
    scanner: Callable[[pathlib.Path], Mapping[str, Any]] | None = None,
    top_n: int = 8,
    timeout_s: float = DEFAULT_HARVESTER_TIMEOUT_S,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Harvest architectural god-files / contention hubs via ``fractalpus.architect``."""
    timeout_s = _require_finite_timeout(timeout_s, "timeout_s")

    def _run_scan() -> Mapping[str, Any]:
        if scanner is not None:
            return scanner(repo_root)
        from fractalpus.architect import scan_contention

        return scan_contention(
            str(repo_root),
            top_n=max(1, int(top_n)),
            max_commits=50,
            git_timeout_s=2.0,
            emit_ledger=False,
        )

    try:
        if scanner is not None:
            report = _run_scan()
        else:
            pool = ThreadPoolExecutor(max_workers=1)
            fut = pool.submit(_run_scan)
            try:
                report = fut.result(timeout=max(1.0, float(timeout_s)))
            except FuturesTimeoutError:
                pool.shutdown(wait=False, cancel_futures=True)
                return [], {"status": "degraded", "reason": "timeout", "count": 0}
            else:
                pool.shutdown(wait=False)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
        return [], {"status": "degraded", "reason": type(exc).__name__, "count": 0}

    if not isinstance(report, Mapping):
        return [], {"status": "degraded", "reason": "unexpected_scan_shape", "count": 0}

    raw_hotspots: list[Any] = []
    for key in ("hotspots", "god_files", "monoliths", "top_files", "files"):
        val = report.get(key)
        if isinstance(val, list) and val:
            raw_hotspots = val
            break

    candidates: list[dict[str, Any]] = []
    for item in raw_hotspots[: max(1, int(top_n))]:
        if not isinstance(item, Mapping):
            continue
        rel_path = _relative_repo_label(str(item.get("path") or item.get("file") or ""), repo_root)
        if not rel_path:
            continue
        score = item.get("contention_score") or item.get("score") or item.get("loc") or 0
        loc = item.get("loc") or item.get("lines") or None
        stem = pathlib.PurePosixPath(rel_path).stem or rel_path
        candidates.append(
            _make_candidate(
                signal_source="architect",
                key=f"godfile:{rel_path}",
                title=f"[Architect] Strangler-Fig modularize `{stem}`",
                summary=(
                    f"Contention/god-file hotspot `{rel_path}` "
                    f"(score={score}" + (f", loc={loc}" if loc else "") + ")."
                ),
                live_verification=(
                    f"Run `fractalpus architect scan` and confirm contention score / LOC for "
                    f"`{rel_path}` drops after extracting cohesive cells with existing tests green."
                ),
                labels=["type:hygiene", "level:L3"],
                priority="priority:P2",
                owned_paths=[rel_path],
                evidence={"path": rel_path, "score": score, "loc": loc},
            )
        )
    return candidates, {"status": "ok", "count": len(candidates), "hotspots_seen": len(raw_hotspots)}


def harvest_mission_signals(
    repo_root: pathlib.Path,
    *,
    ops_dir: pathlib.Path | None = None,
    repo: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Harvest north-star tracks from ``.ops/MISSION.json`` ONLY when active, matching repo, unsuperseded."""
    eff_ops = ops_dir or (repo_root / ".ops")
    mission_path = eff_ops / "MISSION.json"
    if not mission_path.is_file():
        return [], {"status": "skipped", "reason": "mission_missing", "count": 0}
    try:
        mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        return [], {"status": "degraded", "reason": type(exc).__name__, "count": 0}
    if not isinstance(mission, Mapping):
        return [], {"status": "degraded", "reason": "invalid_mission_json", "count": 0}

    status = str(mission.get("status") or "").strip().lower()
    superseded_by = mission.get("superseded_by")
    scope_repo = str(mission.get("scope_repo") or "").strip()
    if status != "active":
        return [], {"status": "skipped", "reason": f"mission_status_{status or 'unknown'}", "count": 0}
    if superseded_by is not None:
        return [], {"status": "skipped", "reason": "mission_superseded", "count": 0}
    if repo and scope_repo and scope_repo.lower() != repo.strip().lower():
        return [], {"status": "skipped", "reason": "mission_scope_repo_mismatch", "count": 0}

    candidates: list[dict[str, Any]] = []
    north_star = mission.get("north_star")
    tracks: list[str] = []
    skipped_metadata = 0
    if isinstance(north_star, str) and north_star.strip():
        tracks = [north_star.strip()]
    elif isinstance(north_star, Mapping):
        for k, v in north_star.items():
            key_norm = str(k).strip().lower()
            if key_norm in _MISSION_NON_ACTIONABLE_KEYS:
                skipped_metadata += 1
                continue
            if isinstance(v, str) and v.strip():
                tracks.append(f"{k}: {v.strip()}")
            elif isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item.strip():
                        tracks.append(item.strip())
    elif isinstance(north_star, list):
        tracks = [str(item).strip() for item in north_star if str(item).strip()]

    for idx, track_text in enumerate(tracks[:5]):
        key = f"north_star:{idx}:{_normalize_title(track_text)[:48]}"
        short = track_text[:84].rstrip()
        candidates.append(
            _make_candidate(
                signal_source="mission",
                key=key,
                title=f"[Mission] Advance active track: {short}",
                summary=track_text[:240],
                live_verification=(
                    "Verify the scoped mission capability end-to-end with a live CLI/runtime receipt "
                    "matching the active mission stop condition."
                ),
                labels=["type:feature", "level:L2"],
                priority="priority:P1",
                evidence={"scope_repo": scope_repo or repo or None},
            )
        )
    return candidates, {
        "status": "ok",
        "count": len(candidates),
        "scope_repo": scope_repo or None,
        "skipped_metadata": skipped_metadata,
    }


def deduplicate_candidates(
    candidates: Sequence[Mapping[str, Any]],
    existing_issues: Sequence[Mapping[str, Any]],
    *,
    title_overlap_threshold: float = 0.55,
    combined_overlap_threshold: float = 0.60,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strictly deduplicate candidates against open + recently closed issues and each other."""
    for name, val in (
        ("title_overlap_threshold", title_overlap_threshold),
        ("combined_overlap_threshold", combined_overlap_threshold),
    ):
        if isinstance(val, bool):
            raise TypeError(f"{name} must be a finite float in [0.0, 1.0], got bool")
        fval = float(val)
        if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
            raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {val!r}")
    existing_index: list[dict[str, Any]] = []
    for issue in existing_issues:
        if not isinstance(issue, Mapping) or "pull_request" in issue:
            continue
        num = issue.get("number")
        ex_title = str(issue.get("title") or "")
        ex_body = str(issue.get("body") or "")
        fp_match = re.search(r"fingerprint=([0-9a-f]{12,32})", ex_body)
        existing_index.append(
            {
                "number": num,
                "state": str(issue.get("state") or "open").lower(),
                "title": ex_title,
                "norm_title": _normalize_title(ex_title),
                "title_tokens": _tokenize(ex_title),
                "combined_tokens": _tokenize(f"{ex_title} {ex_body[:600]}"),
                "fingerprint": fp_match.group(1) if fp_match else "",
            }
        )

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    seen_norm_titles: set[str] = set()

    for cand in candidates:
        c_title = str(cand.get("title") or "")
        c_body = str(cand.get("body") or "")
        c_fp = str(cand.get("fingerprint") or "")
        c_norm = _normalize_title(c_title)
        c_title_toks = _tokenize(c_title)
        c_comb_toks = _tokenize(f"{c_title} {c_body[:600]}")

        dup_reason = ""
        matched_issue: Any = None
        if c_fp and c_fp in seen_fps:
            dup_reason = "candidate_fingerprint_duplicate"
        elif c_norm and c_norm in seen_norm_titles:
            dup_reason = "candidate_title_duplicate"
        else:
            for ex in existing_index:
                if c_fp and ex["fingerprint"] and c_fp == ex["fingerprint"]:
                    dup_reason = f"fingerprint_match_{ex['state']}"
                    matched_issue = ex["number"]
                    break
                if c_norm and ex["norm_title"] and c_norm == ex["norm_title"]:
                    dup_reason = f"exact_title_match_{ex['state']}"
                    matched_issue = ex["number"]
                    break
                if c_title_toks and ex["title_tokens"]:
                    t_jaccard = len(c_title_toks & ex["title_tokens"]) / len(
                        c_title_toks | ex["title_tokens"]
                    )
                    if t_jaccard >= title_overlap_threshold:
                        dup_reason = f"title_overlap_{ex['state']}:{t_jaccard:.2f}"
                        matched_issue = ex["number"]
                        break
                if c_comb_toks and ex["combined_tokens"]:
                    b_jaccard = len(c_comb_toks & ex["combined_tokens"]) / len(
                        c_comb_toks | ex["combined_tokens"]
                    )
                    if b_jaccard >= combined_overlap_threshold:
                        dup_reason = f"content_overlap_{ex['state']}:{b_jaccard:.2f}"
                        matched_issue = ex["number"]
                        break

        if dup_reason:
            dropped.append(
                {
                    "fingerprint": c_fp,
                    "signal_source": cand.get("signal_source"),
                    "title": c_title,
                    "reason": dup_reason,
                    "matched_issue": matched_issue,
                }
            )
            continue

        if c_fp:
            seen_fps.add(c_fp)
        if c_norm:
            seen_norm_titles.add(c_norm)
        kept.append(dict(cand))

    return kept, dropped


def _fetch_issues_by_state(
    repo: str,
    *,
    state: str,
    limit: int,
    run_gh_fn: Callable[..., str],
) -> list[dict[str, Any]]:
    raw = run_gh_fn(
        [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            state,
            "--limit",
            str(max(1, int(limit))),
            "--json",
            "number,title,body,state,labels,url,closedAt,updatedAt",
        ]
    )
    if not raw or not raw.strip():
        return []
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


def build_replenishment_plan(
    *,
    repo: str = "",
    repo_root: pathlib.Path | None = None,
    ops_dir: pathlib.Path | None = None,
    low_water_mark: int | None = None,
    parent_epic: int | None = None,
    closed_limit: int = DEFAULT_CLOSED_LIMIT,
    signals: Sequence[str] | None = None,
    fast: bool = False,
    harvester_timeout_s: float = DEFAULT_HARVESTER_TIMEOUT_S,
    emit_progress: bool = False,
    open_issues: Sequence[Mapping[str, Any]] | None = None,
    closed_issues: Sequence[Mapping[str, Any]] | None = None,
    run_gh_fn: Callable[..., str] | None = None,
    wiring_runner: Callable[[list[str]], str] | None = None,
    architect_scanner: Callable[[pathlib.Path], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a Bucket-A-scrubbed, deduplicated roadmap replenishment plan."""
    t_start = time.monotonic()
    eff_root = _resolve_repo_root(repo_root)
    eff_ops = _resolve_ops_dir(eff_root, ops_dir)
    gh_runner = run_gh_fn or _facade_attr("run_gh", run_gh)
    eff_repo = repo.strip() if repo else ""
    if not eff_repo:
        try:
            eff_repo = _facade_attr("resolve_repo", resolve_repo)("")
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
            eff_repo = ""

    lwm = (
        max(0, int(low_water_mark))
        if low_water_mark is not None
        else _read_config_low_water_mark(eff_ops)
    )
    eff_timeout = max(0.25, _require_finite_timeout(harvester_timeout_s, "harvester_timeout_s"))

    gh_errors: list[str] = []
    need_open = open_issues is None and bool(eff_repo)
    need_closed = closed_issues is None and bool(eff_repo)
    eff_open: list[dict[str, Any]] = (
        [dict(i) for i in open_issues if isinstance(i, Mapping)]
        if open_issues is not None
        else []
    )
    eff_closed: list[dict[str, Any]] = (
        [dict(i) for i in closed_issues if isinstance(i, Mapping)]
        if closed_issues is not None
        else []
    )

    if need_open and need_closed:
        with ThreadPoolExecutor(max_workers=2) as gh_pool:
            fut_open = gh_pool.submit(
                _fetch_issues_by_state, eff_repo, state="open", limit=500, run_gh_fn=gh_runner
            )
            fut_closed = gh_pool.submit(
                _fetch_issues_by_state,
                eff_repo,
                state="closed",
                limit=closed_limit,
                run_gh_fn=gh_runner,
            )
            try:
                eff_open = fut_open.result()
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
                eff_open = []
                gh_errors.append(f"open_issues:{type(exc).__name__}")
            try:
                eff_closed = fut_closed.result()
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
                eff_closed = []
                gh_errors.append(f"closed_issues:{type(exc).__name__}")
    elif need_open:
        try:
            eff_open = _fetch_issues_by_state(eff_repo, state="open", limit=500, run_gh_fn=gh_runner)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            eff_open = []
            gh_errors.append(f"open_issues:{type(exc).__name__}")
    elif need_closed:
        try:
            eff_closed = _fetch_issues_by_state(
                eff_repo, state="closed", limit=closed_limit, run_gh_fn=gh_runner
            )
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            eff_closed = []
            gh_errors.append(f"closed_issues:{type(exc).__name__}")

    runway = compute_backlog_runway(eff_open, low_water_mark=lwm, repo=eff_repo)
    if emit_progress:
        gh_ms = int((time.monotonic() - t_start) * 1000)
        print(
            f"[replenish] runway: ready={runway['ready_count']}/{runway['low_water_mark']} "
            f"deficit={runway['deficit']} ({gh_ms}ms)",
            file=sys.stderr,
        )

    if signals:
        enabled_signals = [s.strip().lower() for s in signals if s.strip()]
    elif fast:
        enabled_signals = list(FAST_SIGNAL_SOURCES)
    else:
        enabled_signals = list(DEFAULT_SIGNAL_SOURCES)

    harvested: list[dict[str, Any]] = []
    signal_stats: dict[str, dict[str, Any]] = {}

    if fast and not signals:
        for skipped_name in DEFAULT_SIGNAL_SOURCES:
            if skipped_name not in enabled_signals:
                signal_stats[skipped_name] = {
                    "status": "skipped",
                    "reason": "fast_mode",
                    "count": 0,
                    "elapsed_ms": 0,
                }

    harvester_jobs: dict[str, Callable[[], tuple[list[dict[str, Any]], dict[str, Any]]]] = {}
    if "organ_wiring" in enabled_signals:
        harvester_jobs["organ_wiring"] = lambda: harvest_organ_wiring_signals(
            eff_root, runner=wiring_runner, timeout_s=eff_timeout
        )
    if "reopen_radar" in enabled_signals:
        harvester_jobs["reopen_radar"] = lambda: harvest_reopen_radar_signals(
            eff_root, ops_dir=eff_ops
        )
    if "graveyard" in enabled_signals:
        harvester_jobs["graveyard"] = lambda: harvest_graveyard_signals(
            eff_root, ops_dir=eff_ops
        )
    if "architect" in enabled_signals:
        harvester_jobs["architect"] = lambda: harvest_architect_signals(
            eff_root, scanner=architect_scanner, timeout_s=eff_timeout
        )
    if "mission" in enabled_signals:
        harvester_jobs["mission"] = lambda: harvest_mission_signals(
            eff_root, ops_dir=eff_ops, repo=eff_repo
        )

    if harvester_jobs:
        pool = ThreadPoolExecutor(max_workers=len(harvester_jobs))
        start_times: dict[str, float] = {}
        futures = {}
        for name, fn in harvester_jobs.items():
            start_times[name] = time.monotonic()
            futures[name] = pool.submit(fn)
        try:
            for name, fut in futures.items():
                remaining = max(0.05, eff_timeout - (time.monotonic() - start_times[name]))
                try:
                    items, stats = fut.result(timeout=remaining)
                    elapsed_ms = int((time.monotonic() - start_times[name]) * 1000)
                    stats_with_timing = dict(stats)
                    stats_with_timing["elapsed_ms"] = elapsed_ms
                    harvested.extend(items)
                    signal_stats[name] = stats_with_timing
                except FuturesTimeoutError:
                    elapsed_ms = int((time.monotonic() - start_times[name]) * 1000)
                    signal_stats[name] = {
                        "status": "degraded",
                        "reason": "timeout",
                        "count": 0,
                        "elapsed_ms": elapsed_ms,
                    }
                except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError) as exc:
                    elapsed_ms = int((time.monotonic() - start_times[name]) * 1000)
                    signal_stats[name] = {
                        "status": "degraded",
                        "reason": type(exc).__name__,
                        "count": 0,
                        "elapsed_ms": elapsed_ms,
                    }
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    if emit_progress:
        parts = [
            f"{k}={v.get('status')}({v.get('count', 0)},{v.get('elapsed_ms', 0)}ms)"
            for k, v in signal_stats.items()
        ]
        total_ms = int((time.monotonic() - t_start) * 1000)
        print(
            f"[replenish] signals: {' '.join(parts)} | total={total_ms}ms",
            file=sys.stderr,
        )

    # Rank harvested items P0 -> P1 -> P2 before dedup so highest-priority wins collisions.
    harvested.sort(
        key=lambda c: (
            _PRIORITY_RANK.get(str(c.get("priority") or "priority:P2"), 9),
            str(c.get("signal_source") or ""),
            str(c.get("title") or ""),
        )
    )

    all_existing = [*eff_open, *eff_closed]
    deduped, dropped_duplicates = deduplicate_candidates(harvested, all_existing)

    # Bucket-A airgap scrub & validate every surviving proposal.
    scrubbed_proposals: list[dict[str, Any]] = []
    rejected_hygiene: list[dict[str, Any]] = []
    total_redactions: list[str] = []
    for cand in deduped:
        scrub_res = scrub_proposal_bucket_a(str(cand.get("title") or ""), str(cand.get("body") or ""))
        total_redactions.extend(scrub_res["redactions"])
        if not scrub_res["clean"]:
            rejected_hygiene.append(
                {
                    "fingerprint": cand.get("fingerprint"),
                    "signal_source": cand.get("signal_source"),
                    "rejected_reasons": scrub_res["rejected_reasons"],
                    "redactions": scrub_res["redactions"],
                }
            )
            continue
        proposal = dict(cand)
        proposal["title"] = scrub_res["title"]
        proposal["body"] = scrub_res["body"]
        proposal["bucket_a_clean"] = True
        proposal["bucket_a_redactions"] = scrub_res["redactions"]
        if parent_epic and parent_epic > 0:
            proposal["parent_epic"] = int(parent_epic)
        scrubbed_proposals.append(proposal)

    deficit = runway["deficit"]
    selected_proposals = scrubbed_proposals[:deficit] if deficit > 0 else []

    epic_title = f"[Backlog Replenishment] Automated Runway Tracks ({len(selected_proposals)} sub-issues)"
    epic_body = (
        "## Strategic Objective\n"
        f"Replenish ready backlog runway (ready={runway['ready_count']}, "
        f"low_water_mark={runway['low_water_mark']}, deficit={deficit}) from verified organism signals.\n\n"
        "## Signal Sources\n"
        + "\n".join(f"- `{k}`: {v.get('status')} ({v.get('count', 0)} candidates)" for k, v in signal_stats.items())
        + "\n\n## Adoption / Outcome Criteria\n"
        "- Each child ticket passes its falsifiable live verification criterion.\n"
        "- Zero duplicate or Bucket-A-violating issues minted."
    )
    epic_scrub = scrub_proposal_bucket_a(epic_title, epic_body)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "repo": eff_repo,
        "fast_mode": bool(fast),
        "elapsed_ms": int((time.monotonic() - t_start) * 1000),
        "runway": runway,
        "signals": signal_stats,
        "harvested_count": len(harvested),
        "dedup": {
            "existing_open_checked": len(eff_open),
            "existing_closed_checked": len(eff_closed),
            "kept_count": len(deduped),
            "dropped_count": len(dropped_duplicates),
            "dropped": dropped_duplicates,
        },
        "hygiene": {
            "bucket_a_verified": len(rejected_hygiene) == 0 and epic_scrub["clean"],
            "accepted_count": len(scrubbed_proposals),
            "rejected_count": len(rejected_hygiene),
            "rejected": rejected_hygiene,
            "redactions_applied": sorted(set(total_redactions + epic_scrub["redactions"])),
        },
        "epic": {
            "number": int(parent_epic) if (parent_epic and parent_epic > 0) else None,
            "title": epic_scrub["title"],
            "body": epic_scrub["body"],
            "labels": ["type:epic", "level:L1", "priority:P1", "status:ready"],
            "bucket_a_clean": epic_scrub["clean"],
        },
        "proposals": selected_proposals,
        "candidate_pool_count": len(scrubbed_proposals),
        "candidate_pool": scrubbed_proposals,
        "gh_errors": gh_errors,
        "mutated": False,
    }


def apply_replenishment_plan(
    plan: Mapping[str, Any],
    *,
    repo: str = "",
    parent_epic: int | None = None,
    run_gh_fn: Callable[..., str] | None = None,
    get_node_fn: Callable[[str, int], dict[str, Any]] | None = None,
    link_subissue_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Mint planned Epic (if needed) and Sub-Issues with native sub-issue links."""
    gh_runner = run_gh_fn or _facade_attr("run_gh", run_gh)
    get_node = get_node_fn or _facade_attr("_get_issue_node", _get_issue_node)
    link_fn = link_subissue_fn or _facade_attr("link_subissue", link_subissue)

    eff_repo = (repo or str(plan.get("repo") or "")).strip()
    if not eff_repo:
        raise ValueError("Cannot apply replenishment plan without a target repository.")

    proposals = list(plan.get("proposals") or [])
    if not proposals:
        return {"applied": False, "reason": "no_proposals_needed", "epic": None, "created": []}

    # Fail-closed Bucket-A validation before any GitHub mutation.
    for prop in proposals:
        guard_outgoing_payload(
            title=str(prop.get("title") or ""),
            body=str(prop.get("body") or ""),
            action="create",
            block_on_violation=True,
        )

    eff_epic = parent_epic or (plan.get("epic") or {}).get("number")
    epic_info: dict[str, Any] | None = None
    if eff_epic and int(eff_epic) > 0:
        epic_num = int(eff_epic)
        epic_info = get_node(eff_repo, epic_num)
    else:
        epic_spec = plan.get("epic") or {}
        epic_title = str(epic_spec.get("title") or "[Backlog Replenishment] Automated Runway Tracks")
        epic_body = str(epic_spec.get("body") or "")
        guard_outgoing_payload(
            title=epic_title,
            body=epic_body,
            action="create",
            block_on_violation=True,
        )
        cmd = ["issue", "create", "-R", eff_repo, "--title", epic_title, "--body-file", "-"]
        for lb in epic_spec.get("labels") or ["type:epic", "level:L1", "status:ready"]:
            cmd.extend(["--label", str(lb)])
        url = gh_runner(cmd, stdin_text=epic_body)
        epic_num = int(url.rstrip("/").split("/")[-1])
        epic_info = get_node(eff_repo, epic_num)

    created: list[dict[str, Any]] = []
    for prop in proposals:
        title = str(prop["title"])
        body = str(prop["body"])
        cmd = ["issue", "create", "-R", eff_repo, "--title", title, "--body-file", "-"]
        for lb in prop.get("labels") or ["status:ready"]:
            cmd.extend(["--label", str(lb)])
        url = gh_runner(cmd, stdin_text=body)
        child_num = int(url.rstrip("/").split("/")[-1])
        child_info = get_node(eff_repo, child_num)
        link_res = link_fn(
            epic_info["id"],
            child_info["id"],
            epic_number=epic_info["number"],
            child_number=child_num,
            replace_parent=False,
        )
        created.append(
            {
                "number": child_num,
                "title": title,
                "url": child_info.get("url") or url,
                "linked_to_epic": epic_info["number"],
                "link_result": link_res,
            }
        )

    return {
        "applied": True,
        "repo": eff_repo,
        "epic": {"number": epic_info["number"], "url": epic_info.get("url")},
        "created": created,
    }


def _render_markdown(plan: Mapping[str, Any]) -> str:
    rw = plan.get("runway") or {}
    dedup = plan.get("dedup") or {}
    hyg = plan.get("hygiene") or {}
    lines = [
        f"# Roadmap Track-Layer Replenishment — `{plan.get('repo') or '<unspecified>'}`",
        "",
        (
            f"- **Runway:** ready=`{rw.get('ready_count', 0)}` / "
            f"low_water_mark=`{rw.get('low_water_mark', DEFAULT_LOW_WATER_MARK)}` · "
            f"deficit=`{rw.get('deficit', 0)}` · "
            f"needs_replenishment=`{rw.get('needs_replenishment', False)}`"
        ),
        (
            f"- **Active:** in_progress=`{rw.get('in_progress_count', 0)}` · "
            f"epics_open=`{rw.get('epics_open', 0)}`"
        ),
        (
            f"- **Harvest / Dedup / Bucket-A:** harvested=`{plan.get('harvested_count', 0)}` · "
            f"dropped_dups=`{dedup.get('dropped_count', 0)}` · "
            f"bucket_a_verified=`{hyg.get('bucket_a_verified', False)}`"
        ),
    ]
    proposals = list(plan.get("proposals") or [])
    if proposals:
        lines.extend(["", f"## Selected Proposals ({len(proposals)})"])
        for prop in proposals:
            lines.append(
                f"- **[{prop.get('priority')}] {prop.get('title')}** (`{prop.get('signal_source')}`)"
            )
    else:
        lines.extend(["", "No new tickets needed right now (runway healthy or zero unique signals)."])
    return "\n".join(lines)


def check_and_emit_runway_alert(
    repo: str,
    *,
    open_issues: Sequence[Mapping[str, Any]] | None = None,
    repo_root: pathlib.Path | None = None,
    ops_dir: pathlib.Path | None = None,
    run_gh_fn: Callable[..., str] | None = None,
    low_water_mark: int | None = None,
    timeout_s: float = 0.45,
) -> dict[str, Any] | None:
    """Fast, bounded runway check after board close.

    Writes ``.ops/board_runway_alert.json`` and emits ``[BOARD_LOW_RUNWAY]`` on
    stderr when open ready tickets drop below ``low_water_mark``. Never raises.
    """
    try:
        eff_root = _resolve_repo_root(repo_root)
        eff_ops = _resolve_ops_dir(eff_root, ops_dir)
        lwm = (
            max(0, int(low_water_mark))
            if low_water_mark is not None
            else _read_config_low_water_mark(eff_ops)
        )
        if open_issues is not None:
            eff_open = [dict(i) for i in open_issues if isinstance(i, Mapping)]
        else:
            gh_runner = run_gh_fn or _facade_attr("run_gh", run_gh)
            pool = ThreadPoolExecutor(max_workers=1)
            fut = pool.submit(
                gh_runner,
                [
                    "issue",
                    "list",
                    "-R",
                    repo,
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,labels",
                ],
            )
            try:
                raw = fut.result(timeout=max(0.05, _require_finite_timeout(timeout_s, "timeout_s")))
            except (FuturesTimeoutError, OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError):
                pool.shutdown(wait=False, cancel_futures=True)
                return None
            else:
                pool.shutdown(wait=False)
            if not raw or not str(raw).strip():
                eff_open = []
            else:
                parsed = json.loads(raw)
                eff_open = [dict(i) for i in parsed if isinstance(i, Mapping)] if isinstance(parsed, list) else []

        runway = compute_backlog_runway(eff_open, low_water_mark=lwm, repo=repo)
        alert_path = eff_ops / "board_runway_alert.json"
        if runway["needs_replenishment"]:
            alert: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "signal": "BOARD_LOW_RUNWAY",
                "generated_utc": _utc_now_iso(),
                "repo": repo,
                "ready_count": runway["ready_count"],
                "low_water_mark": runway["low_water_mark"],
                "deficit": runway["deficit"],
                "open_total": runway["open_total"],
                "in_progress_count": runway["in_progress_count"],
                "epics_open": runway["epics_open"],
                "action": "fractalpus board replenish --dry-run --fast",
            }
            try:
                eff_ops.mkdir(parents=True, exist_ok=True)
                alert_path.write_text(json.dumps(alert, indent=2, sort_keys=True), encoding="utf-8")
            except OSError:
                pass
            print(
                f"[BOARD_LOW_RUNWAY] repo={repo} ready={runway['ready_count']}/{runway['low_water_mark']} "
                f"deficit={runway['deficit']} — run: fractalpus board replenish --dry-run --fast",
                file=sys.stderr,
            )
            return alert
        try:
            if alert_path.is_file():
                alert_path.unlink()
        except OSError:
            pass
        return None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError):
        return None


def cmd_replenish(args: argparse.Namespace) -> int:
    """CLI handler for ``fractalpus board replenish``."""
    repo_root = _resolve_repo_root(getattr(args, "repo_root", None))
    ops_dir = _resolve_ops_dir(repo_root, getattr(args, "ops_dir", None))
    lwm_arg = getattr(args, "low_water_mark", None)
    epic_arg = int(getattr(args, "epic", 0) or 0) or None
    closed_limit = int(getattr(args, "closed_limit", DEFAULT_CLOSED_LIMIT) or DEFAULT_CLOSED_LIMIT)
    signals = getattr(args, "signal", None) or None
    fast_mode = bool(getattr(args, "fast", False))
    timeout_arg = getattr(args, "harvester_timeout", None)
    harvester_timeout_s = (
        float(timeout_arg) if timeout_arg is not None else DEFAULT_HARVESTER_TIMEOUT_S
    )
    json_mode = bool(getattr(args, "json", False))
    apply_mode = bool(getattr(args, "apply", False)) and not bool(getattr(args, "dry_run", False))

    plan = build_replenishment_plan(
        repo=str(getattr(args, "repo", "") or ""),
        repo_root=repo_root,
        ops_dir=ops_dir,
        low_water_mark=lwm_arg,
        parent_epic=epic_arg,
        closed_limit=closed_limit,
        signals=signals,
        fast=fast_mode,
        harvester_timeout_s=harvester_timeout_s,
        emit_progress=not json_mode,
    )

    if apply_mode:
        apply_result = apply_replenishment_plan(
            plan,
            repo=str(plan.get("repo") or ""),
            parent_epic=epic_arg,
        )
        plan["mutated"] = bool(apply_result.get("applied"))
        plan["apply_result"] = apply_result

    if json_mode:
        print(json.dumps(plan, indent=2, sort_keys=True))
    else:
        print(_render_markdown(plan))
    return 0


__all__ = [
    "DEFAULT_CLOSED_LIMIT",
    "DEFAULT_HARVESTER_TIMEOUT_S",
    "DEFAULT_LOW_WATER_MARK",
    "DEFAULT_SIGNAL_SOURCES",
    "FAST_SIGNAL_SOURCES",
    "SCHEMA_VERSION",
    "apply_replenishment_plan",
    "build_replenishment_plan",
    "check_and_emit_runway_alert",
    "cmd_replenish",
    "compute_backlog_runway",
    "deduplicate_candidates",
    "harvest_architect_signals",
    "harvest_graveyard_signals",
    "harvest_mission_signals",
    "harvest_organ_wiring_signals",
    "harvest_reopen_radar_signals",
    "scrub_proposal_bucket_a",
]
