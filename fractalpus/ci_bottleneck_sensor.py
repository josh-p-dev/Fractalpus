"""Autonomic CI Step Bottleneck & Cross-OS Skew Sensor.

Pure-stdlib telemetry analyzer that detects:
1. Static / quarantine / lint steps exceeding a fast-path time budget (default > 30s).
2. Dominant single steps consuming >= 60% of a long job (>= 180s).
3. Cross-OS matrix skew >= 3.0x where the slower step takes >= 45s (normalizing
   platform suffixes such as ``(Unix)``, ``(Windows)``, ``(Linux)``, ``(macOS)``).

Persists deduplicated, redacted findings to ``.ops/metafriction_events.jsonl``
and can auto-file deduplicated ``priority:p1`` GitHub issues fail-open.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


_STATIC_STEP_RE = re.compile(
    r"\b(quarantine|static|hazard|lint|hygiene|format|ruff|mypy|typecheck|borax|anti-theater)\b",
    re.IGNORECASE,
)

_PLATFORM_SUFFIX_RE = re.compile(
    r"\s*\((?:unix|windows|linux|macos|darwin|ubuntu|win32|linux-x86_64|macos-arm64|windows-x86_64)\)\s*$",
    re.IGNORECASE,
)

_SENSITIVE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\s\"']+|/Users/[^\s\"']+|/home/[^\s\"']+)"
)


def _parse_iso_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _duration_seconds(started_at: Any, completed_at: Any, explicit_s: Any = None) -> float | None:
    if explicit_s is not None:
        if isinstance(explicit_s, (int, float)) and not isinstance(explicit_s, bool) and explicit_s >= 0:
            return float(explicit_s)
        return None
    start_dt = _parse_iso_ts(started_at)
    end_dt = _parse_iso_ts(completed_at)
    if start_dt is None or end_dt is None:
        return None
    delta = (end_dt - start_dt).total_seconds()
    if delta < 0:
        return None
    return delta


def normalize_step_name(name: str) -> str:
    """Normalize a CI step name by stripping trailing OS/platform suffixes."""
    cleaned = _PLATFORM_SUFFIX_RE.sub("", str(name or "").strip())
    return re.sub(r"\s+", " ", cleaned).strip()


def _redact_text(text: str) -> str:
    return _SENSITIVE_PATH_RE.sub("<REDACTED_PATH>", str(text or ""))


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _fingerprint(kind: str, *parts: str) -> str:
    raw = "|".join([kind, *(str(p).strip().lower() for p in parts)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def analyze_workflow_run_jobs(
    jobs_payload: dict[str, Any] | list[dict[str, Any]],
    *,
    static_step_budget_s: float = 30.0,
    dominant_step_ratio: float = 0.60,
    dominant_job_min_s: float = 180.0,
    matrix_skew_ratio: float = 3.0,
    matrix_skew_min_s: float = 45.0,
) -> dict[str, Any]:
    """Analyze GitHub Actions workflow jobs for step bottlenecks and cross-OS skew."""
    if isinstance(jobs_payload, dict):
        if "jobs" not in jobs_payload or not isinstance(jobs_payload.get("jobs"), list):
            return {
                "ok": False,
                "classification": "malformed_payload",
                "error": "jobs_payload dict must contain a 'jobs' list",
                "jobs_analyzed": 0,
                "finding_count": 0,
                "findings": [],
            }
        raw_jobs = jobs_payload["jobs"]
    elif isinstance(jobs_payload, list):
        raw_jobs = jobs_payload
    else:
        return {
            "ok": False,
            "classification": "malformed_payload",
            "error": f"jobs_payload must be dict or list, got {type(jobs_payload).__name__}",
            "jobs_analyzed": 0,
            "finding_count": 0,
            "findings": [],
        }

    jobs = [j for j in raw_jobs if isinstance(j, dict)]
    if raw_jobs and not jobs:
        return {
            "ok": False,
            "classification": "malformed_payload",
            "error": "jobs_payload 'jobs' list contains no valid job dicts",
            "jobs_analyzed": 0,
            "finding_count": 0,
            "findings": [],
        }
    findings: list[dict[str, Any]] = []
    invalid_timing_count = 0
    # Map normalized_step_name -> list of (duration_s, job_name, raw_step_name)
    step_samples: dict[str, list[tuple[float, str, str]]] = {}

    for job in jobs:
        job_name = _redact_text(str(job.get("name") or "unknown-job"))
        steps = [s for s in (job.get("steps") or []) if isinstance(s, dict)]

        step_durations: list[tuple[str, str, float]] = []
        for step in steps:
            raw_step_name = _redact_text(str(step.get("name") or "unnamed-step"))
            dur_s = _duration_seconds(
                step.get("started_at"),
                step.get("completed_at"),
                step.get("duration_s"),
            )
            if dur_s is None:
                invalid_timing_count += 1
                continue
            norm_name = normalize_step_name(raw_step_name)
            step_durations.append((raw_step_name, norm_name, dur_s))
            step_samples.setdefault(norm_name, []).append((dur_s, job_name, raw_step_name))

            # 1. Static / quarantine / lint step over budget
            if _STATIC_STEP_RE.search(norm_name) and dur_s > static_step_budget_s:
                findings.append(
                    {
                        "kind": "static_step_over_budget",
                        "severity": "p1",
                        "fingerprint": _fingerprint("static_step_over_budget", norm_name),
                        "job_name": job_name,
                        "step_name": raw_step_name,
                        "normalized_step_name": norm_name,
                        "duration_s": round(dur_s, 2),
                        "budget_s": static_step_budget_s,
                        "summary": (
                            f"Static/quarantine/lint step '{raw_step_name}' in '{job_name}' "
                            f"took {dur_s:.1f}s (budget {static_step_budget_s:.0f}s)."
                        ),
                    }
                )

        job_dur_s = _duration_seconds(
            job.get("started_at"),
            job.get("completed_at"),
            job.get("duration_s"),
        )
        if job_dur_s is None and step_durations:
            job_dur_s = sum(d for _, _, d in step_durations)
        if job_dur_s is None:
            invalid_timing_count += 1

        # 2. Single step >= dominant_step_ratio of a job >= dominant_job_min_s
        if job_dur_s is not None and job_dur_s >= dominant_job_min_s and job_dur_s > 0:
            for raw_step_name, norm_name, dur_s in step_durations:
                ratio = dur_s / job_dur_s
                if ratio >= dominant_step_ratio:
                    findings.append(
                        {
                            "kind": "dominant_step",
                            "severity": "p1",
                            "fingerprint": _fingerprint("dominant_step", job_name, norm_name),
                            "job_name": job_name,
                            "step_name": raw_step_name,
                            "normalized_step_name": norm_name,
                            "duration_s": round(dur_s, 2),
                            "job_duration_s": round(job_dur_s, 2),
                            "ratio": round(ratio, 3),
                            "summary": (
                                f"Step '{raw_step_name}' consumed {ratio * 100:.1f}% "
                                f"({dur_s:.1f}s / {job_dur_s:.1f}s) of job '{job_name}'."
                            ),
                        }
                    )

    # 3. Cross-OS matrix skew >= matrix_skew_ratio where slower step >= matrix_skew_min_s
    for norm_name, samples in sorted(step_samples.items()):
        if len(samples) < 2:
            continue
        # Only compare across distinct jobs
        distinct_jobs = {job_name for _, job_name, _ in samples}
        if len(distinct_jobs) < 2:
            continue
        samples_sorted = sorted(samples, key=lambda item: item[0])
        fast_dur, fast_job, _ = samples_sorted[0]
        slow_dur, slow_job, slow_raw = samples_sorted[-1]
        if slow_dur < matrix_skew_min_s:
            continue
        denom = max(fast_dur, 0.5)
        skew = slow_dur / denom
        if skew >= matrix_skew_ratio:
            findings.append(
                {
                    "kind": "cross_os_matrix_skew",
                    "severity": "p1",
                    "fingerprint": _fingerprint("cross_os_matrix_skew", norm_name),
                    "normalized_step_name": norm_name,
                    "slow_job": slow_job,
                    "slow_step_name": slow_raw,
                    "slow_duration_s": round(slow_dur, 2),
                    "fast_job": fast_job,
                    "fast_duration_s": round(fast_dur, 2),
                    "skew_ratio": round(skew, 2),
                    "summary": (
                        f"Cross-OS skew {skew:.1f}x on '{norm_name}': "
                        f"'{slow_job}' took {slow_dur:.1f}s vs '{fast_job}' {fast_dur:.1f}s."
                    ),
                }
            )

    # Deduplicate findings by fingerprint while preserving order
    deduped: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for item in findings:
        fp = str(item.get("fingerprint") or "")
        if fp and fp in seen_fps:
            continue
        if fp:
            seen_fps.add(fp)
        deduped.append(item)

    if invalid_timing_count > 0 and not deduped:
        return {
            "ok": False,
            "classification": "invalid_timing",
            "error": f"missing or invalid timing data on {invalid_timing_count} job(s)/step(s)",
            "jobs_analyzed": len(jobs),
            "finding_count": 0,
            "findings": [],
        }

    result: dict[str, Any] = {
        "ok": len(deduped) == 0,
        "jobs_analyzed": len(jobs),
        "finding_count": len(deduped),
        "findings": deduped,
    }
    if invalid_timing_count > 0:
        result["invalid_timing_count"] = invalid_timing_count
    return result


def record_metafriction_events(
    findings: list[dict[str, Any]],
    ops_dir: Path | str,
    *,
    pr_number: int | None = None,
    repo: str = "",
) -> dict[str, Any]:
    """Append deduplicated, redacted findings to ``<ops_dir>/metafriction_events.jsonl``."""
    ops_path = Path(ops_dir)
    ops_path.mkdir(parents=True, exist_ok=True)
    events_file = ops_path / "metafriction_events.jsonl"

    existing_fps: set[str] = set()
    if events_file.is_file():
        for line in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            fp = str(row.get("fingerprint") or "")
            if fp:
                existing_fps.add(fp)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    written = 0
    skipped = 0
    with events_file.open("a", encoding="utf-8") as fh:
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            fp = str(finding.get("fingerprint") or _fingerprint(str(finding.get("kind") or "unknown")))
            if fp in existing_fps:
                skipped += 1
                continue
            existing_fps.add(fp)
            event = {
                "ts": now_iso,
                "source": "ci_bottleneck_sensor",
                "tag": "METAFRICTION_CI_BOTTLENECK",
                "fingerprint": fp,
                "repo": _redact_text(repo),
                "pr_number": pr_number,
                "kind": str(finding.get("kind") or ""),
                "severity": str(finding.get("severity") or "p1"),
                "summary": _redact_text(str(finding.get("summary") or "")),
                "finding": _redact_value(finding),
            }
            fh.write(json.dumps(event, sort_keys=True) + "\n")
            written += 1

    return {
        "events_file": str(events_file),
        "written": written,
        "skipped_duplicates": skipped,
    }


def fetch_pr_workflow_jobs(repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Query GitHub Actions jobs for the latest runs on a PR via ``gh`` CLI (fail-open)."""
    try:
        pr_proc = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if pr_proc.returncode != 0:
            return []
        head_sha = str((json.loads(pr_proc.stdout or "{}") or {}).get("headRefOid") or "").strip()
        if not head_sha:
            return []

        runs_proc = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/actions/runs?head_sha={head_sha}&per_page=10",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if runs_proc.returncode != 0:
            return []
        runs = (json.loads(runs_proc.stdout or "{}") or {}).get("workflow_runs") or []
        all_jobs: list[dict[str, Any]] = []
        for run in runs[:5]:
            run_id = run.get("id")
            if not run_id:
                continue
            jobs_proc = subprocess.run(
                ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if jobs_proc.returncode != 0:
                continue
            jobs = (json.loads(jobs_proc.stdout or "{}") or {}).get("jobs") or []
            all_jobs.extend(j for j in jobs if isinstance(j, dict))
        return all_jobs
    except Exception:
        return []


def _auto_file_bottleneck_issue(
    repo: str,
    pr_number: int,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Auto-file a deduplicated ``priority:p1`` GitHub issue (fail-open)."""
    if not findings:
        return {"filed": False, "reason": "no_findings"}

    primary = findings[0]
    fp = str(primary.get("fingerprint") or "")
    title = f"[CI Bottleneck] {primary.get('kind', 'slow_step')}: {primary.get('normalized_step_name') or primary.get('step_name') or 'CI step'}"
    lines = [
        f"Autonomic CI Bottleneck Sensor detected {len(findings)} finding(s) on PR #{pr_number}.",
        f"Fingerprint: `{fp}`",
        "",
        "### Findings",
    ]
    for item in findings[:10]:
        lines.append(f"- **[{item.get('kind')}]** {item.get('summary')}")
    body = "\n".join(lines) + "\n"

    # Prefer fractalpus.board.gh_portal when available
    try:
        from fractalpus.board import gh_portal  # type: ignore[import-not-found]

        if hasattr(gh_portal, "create_or_dedup_issue"):
            res = gh_portal.create_or_dedup_issue(
                repo=repo,
                title=title,
                body=body,
                labels=["priority:p1", "ci-bottleneck"],
                fingerprint=fp,
            )
            return {"filed": True, "via": "gh_portal", "result": res}
    except Exception:
        pass

    # Pure-stdlib gh CLI fallback with title/fingerprint dedup check
    try:
        search_proc = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--search",
                fp,
                "--json",
                "number,url",
                "--limit",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if search_proc.returncode == 0:
            existing = json.loads(search_proc.stdout or "[]")
            if isinstance(existing, list) and existing:
                return {
                    "filed": False,
                    "deduplicated": True,
                    "existing_issue": existing[0],
                }

        create_proc = subprocess.run(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                repo,
                "--title",
                title,
                "--body",
                body,
                "--label",
                "priority:p1",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if create_proc.returncode == 0:
            return {
                "filed": True,
                "via": "gh_cli",
                "url": (create_proc.stdout or "").strip(),
            }
        return {"filed": False, "reason": "gh_create_failed", "rc": create_proc.returncode}
    except Exception as exc:
        return {"filed": False, "reason": f"offline_or_error:{type(exc).__name__}"}


def scan_pr_ci_bottlenecks(
    repo: str,
    pr_number: int,
    *,
    ops_dir: Path | str | None = None,
    auto_file_issue: bool = True,
    jobs_payload: dict[str, Any] | list[dict[str, Any]] | None = None,
    jobs_fetcher: Callable[[str, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Scan a PR's CI workflow jobs for bottlenecks & cross-OS skew (fail-open)."""
    try:
        fetcher = jobs_fetcher if jobs_fetcher is not None else fetch_pr_workflow_jobs
        jobs = jobs_payload if jobs_payload is not None else fetcher(repo, pr_number)
        analysis = analyze_workflow_run_jobs(jobs)
        findings = analysis.get("findings") or []

        record_receipt: dict[str, Any] | None = None
        if findings and ops_dir is not None:
            record_receipt = record_metafriction_events(
                findings,
                ops_dir,
                pr_number=pr_number,
                repo=repo,
            )

        issue_receipt: dict[str, Any] | None = None
        if findings and auto_file_issue:
            issue_receipt = _auto_file_bottleneck_issue(repo, pr_number, findings)

        alert = ""
        if findings:
            top = findings[0].get("summary", "CI bottleneck detected")
            alert = f"[METAFRICTION_CI_BOTTLENECK] PR #{pr_number}: {len(findings)} finding(s) — {top}"

        result: dict[str, Any] = {
            "ok": analysis["ok"],
            "alert": alert,
            "repo": repo,
            "pr_number": pr_number,
            "jobs_analyzed": analysis["jobs_analyzed"],
            "finding_count": analysis["finding_count"],
            "findings": findings,
            "metafriction_log": record_receipt,
            "issue_receipt": issue_receipt,
        }
        if "classification" in analysis:
            result["classification"] = analysis["classification"]
        if "error" in analysis:
            result["error"] = analysis["error"]
        return result
    except Exception as exc:
        return {
            "ok": False,
            "classification": "scan_error",
            "alert": "",
            "repo": repo,
            "pr_number": pr_number,
            "jobs_analyzed": 0,
            "finding_count": 0,
            "findings": [],
            "error": f"fail_closed:{type(exc).__name__}",
        }
