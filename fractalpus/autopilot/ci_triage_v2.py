"""Auto-CI-Triage Sniper v2: deterministic + optional Jev failure triage & dispatch.

Polls open PRs with failing status checks, downloads the failing job log
snippet via ``gh run view``, classifies the failure family, deduplicates by
``(pr_number, head_sha)``, and dispatches a focused 1-hop ``ci-triage-sniper``
on the PR's existing worktree.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

FAILURE_FAMILIES: tuple[str, ...] = (
    "isolated_test_failure",
    "static_lint_or_guard",
    "missing_env_unkeyed_ci",
    "merge_conflict",
    "infra_flake",
)

_RUN_JOB_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
_RUN_ONLY_RE = re.compile(r"/actions/runs/(\d+)")


def _now_ts() -> float:
    return time.time()


def _utc_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else _now_ts()))


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def extract_run_and_job_ids(details_url: str) -> tuple[str | None, str | None]:
    """Extract GitHub Actions ``(run_id, job_id)`` from a check ``detailsUrl``."""
    m = _RUN_JOB_RE.search(details_url or "")
    if m:
        return m.group(1), m.group(2)
    m2 = _RUN_ONLY_RE.search(details_url or "")
    if m2:
        return m2.group(1), None
    return None, None


def classify_failure(
    log_text: str,
    *,
    check_name: str = "",
    use_jev: bool = True,
) -> dict[str, Any]:
    """Classify a CI failure log into one of the 5 canonical failure families.

    Runs deterministic pattern matching first, with optional hosted Jev
    verification via ``fractalpus.jev_adapter`` when ``JEV_API_KEY`` is set.
    """
    haystack = f"{check_name}\n{log_text}".lower()

    if any(
        tok in haystack
        for tok in (
            "merge conflict",
            "conflict (content)",
            "<<<<<<< head",
            "automatic merge failed",
        )
    ):
        family = "merge_conflict"
        directive = "Rebase or merge origin/main into the PR branch and resolve all conflict markers."
    elif any(
        tok in haystack
        for tok in (
            "jev_api_key",
            "api_key not set",
            "missing environment variable",
            "unkeyed ci",
            "secret is not set",
            "missing required env",
        )
    ):
        family = "missing_env_unkeyed_ci"
        directive = "Ensure tests/code gracefully skip or fall back when optional secrets are absent in unkeyed CI."
    elif any(
        tok in haystack
        for tok in (
            "ruff",
            "flake8",
            "mypy",
            "anti_theater_guard",
            "check_public_hygiene",
            "lint",
            "formatting check failed",
            "syntaxerror",
        )
    ):
        family = "static_lint_or_guard"
        directive = "Fix the reported lint, type, hygiene, or anti-theater guard violation and re-verify locally."
    elif any(
        tok in haystack
        for tok in (
            "502 bad gateway",
            "503 service unavailable",
            "connection timed out",
            "runner lost communication",
            "rate limit exceeded",
            "econnreset",
            "tls handshake timeout",
        )
    ):
        family = "infra_flake"
        directive = "Confirm transient CI runner/network flake; rerun failed job if no code regression exists."
    else:
        family = "isolated_test_failure"
        directive = "Reproduce the failing pytest/test case locally, fix the root cause, and push a clean commit."

    used_jev = False
    if use_jev and os.environ.get("JEV_API_KEY"):
        try:
            from fractalpus import jev_adapter

            state = {
                "task": "ci_failure_classification",
                "check_name": check_name,
                "deterministic_family": family,
                "log_tail": log_text[-1500:],
            }
            questions = [
                {
                    "id": "family",
                    "type": "choice",
                    "choices": list(FAILURE_FAMILIES),
                    "instructions": "Select the most accurate root-cause failure family for this CI log.",
                }
            ]
            decision = jev_adapter.ask_pack(
                state,
                questions,
                model=jev_adapter.DEFAULT_MODEL,
                caller_scope="fractalpus.autopilot.ci_triage_v2",
                emit_receipt=True,
            )
            if getattr(decision, "status", None) == "ok":
                answers = getattr(decision, "answers", {}) or {}
                jev_family = answers.get("family")
                if jev_family in FAILURE_FAMILIES:
                    family = str(jev_family)
                    used_jev = True
        except Exception:
            used_jev = False

    return {
        "family": family,
        "directive": directive,
        "used_jev": used_jev,
    }


@dataclass
class CITriageSniperV2:
    """Polls failing open PR checks and dispatches 1-hop triage snipers (deduped per SHA)."""

    repo_root: Path = field(default_factory=lambda: Path.cwd().resolve())
    state_path: Path | None = None
    events_path: Path | None = None
    interval: int = 30
    dry_run: bool = False
    use_jev: bool = True
    log_tail_chars: int = 3500
    subprocess_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    clock: Callable[[], float] = _now_ts

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).resolve()
        if self.state_path is None:
            self.state_path = self.repo_root / ".ops" / "autopilot" / "ci_triage_state.json"
        else:
            self.state_path = Path(self.state_path)
        if self.events_path is None:
            self.events_path = self.repo_root / ".ops" / "autopilot" / "ci_triage_events.jsonl"
        else:
            self.events_path = Path(self.events_path)
        if self.subprocess_runner is None:
            self.subprocess_runner = self._default_run_cmd

    def _default_run_cmd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _find_worktree_for_branch(self, branch_name: str) -> str | None:
        assert self.subprocess_runner is not None
        if not branch_name:
            return None
        proc = self.subprocess_runner(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"]
        )
        if proc.returncode != 0:
            return None
        current_wt: str | None = None
        target_ref = f"refs/heads/{branch_name}"
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                current_wt = line.split(" ", 1)[1].strip()
            elif line.startswith("branch ") and line.split(" ", 1)[1].strip() == target_ref:
                return current_wt
        return None

    def _fetch_open_prs(self) -> list[dict[str, Any]]:
        assert self.subprocess_runner is not None
        proc = self.subprocess_runner(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,headRefName,headRefOid,statusCheckRollup,url,title",
            ]
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        try:
            data = json.loads(proc.stdout)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _fetch_failed_log(self, run_id: str | None, job_id: str | None) -> str:
        assert self.subprocess_runner is not None
        if not run_id:
            return ""
        cmd = ["gh", "run", "view", run_id]
        if job_id:
            cmd.extend(["--job", job_id])
        cmd.append("--log-failed")
        proc = self.subprocess_runner(cmd)
        text = proc.stdout or proc.stderr or ""
        return text[-self.log_tail_chars :]

    def _emit(self, event: dict[str, Any]) -> None:
        record = {"ts": _utc_iso(self.clock()), **event}
        _append_jsonl(self.events_path, record)  # type: ignore[arg-type]

    def _record_merkle(self, payload: dict[str, Any]) -> None:
        """Lazy, fail-open Merkle provenance recording for CI triage actions."""
        try:
            from fractalpus.merkle_provenance import MerkleProvenanceLedger

            ledger = MerkleProvenanceLedger(self.repo_root / ".ops" / "merkle_provenance.jsonl")
            ledger.record_action("custom", "autopilot.ci_triage_v2", payload)
        except Exception:
            pass

    def run_once(self) -> dict[str, Any]:
        """Scan open PRs once and dispatch at most 1 triage sniper per (pr_number, head_sha)."""
        assert self.state_path is not None
        assert self.subprocess_runner is not None

        now = self.clock()
        state: dict[str, Any] = _read_json(self.state_path, {"dispatched": {}})
        dispatched: dict[str, Any] = state.setdefault("dispatched", {})
        prs = self._fetch_open_prs()
        actions: list[dict[str, Any]] = []

        for pr in prs:
            pr_number = pr.get("number")
            head_sha = str(pr.get("headRefOid") or "").strip()
            branch = str(pr.get("headRefName") or "").strip()
            checks = pr.get("statusCheckRollup") or []
            if not pr_number or not head_sha or not isinstance(checks, list):
                continue

            failing_checks = [
                c
                for c in checks
                if isinstance(c, dict)
                and str(c.get("conclusion") or c.get("state") or "").upper()
                in {"FAILURE", "ERROR", "TIMED_OUT"}
            ]
            if not failing_checks:
                continue

            dedupe_key = f"{pr_number}:{head_sha}"
            if dedupe_key in dispatched:
                continue

            first_fail = failing_checks[0]
            check_name = str(first_fail.get("name") or first_fail.get("context") or "ci-check")
            details_url = str(first_fail.get("detailsUrl") or first_fail.get("targetUrl") or "")
            run_id, job_id = extract_run_and_job_ids(details_url)
            log_snippet = self._fetch_failed_log(run_id, job_id)
            classification = classify_failure(
                log_snippet,
                check_name=check_name,
                use_jev=self.use_jev,
            )
            worktree = self._find_worktree_for_branch(branch)

            prompt = (
                f"[CI-TRIAGE-SNIPER] PR #{pr_number} ({branch} @ {head_sha[:12]}) "
                f"failed check '{check_name}' [{classification['family']}].\n"
                f"Directive: {classification['directive']}\n"
                f"Failure trace:\n{log_snippet[-1500:]}"
            )
            cmd = [
                "fractalpus",
                "bus",
                "launch-sniper",
                "--role",
                "ci-triage-sniper",
                "--prompt",
                prompt,
            ]
            if worktree:
                cmd.extend(["--worktree", worktree])

            rc = 0
            if not self.dry_run:
                rc = self.subprocess_runner(cmd).returncode
                dispatched[dedupe_key] = {
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                    "family": classification["family"],
                    "check_name": check_name,
                    "dispatched_at": _utc_iso(now),
                    "returncode": rc,
                }
                self._record_merkle(
                    {
                        "action": "dispatch_ci_triage_sniper",
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": check_name,
                        "family": classification["family"],
                        "used_jev": bool(classification["used_jev"]),
                        "returncode": rc,
                    }
                )

            event = {
                "action": "dispatch_ci_triage_sniper",
                "pr_number": pr_number,
                "head_sha": head_sha,
                "branch": branch,
                "worktree": worktree,
                "check_name": check_name,
                "family": classification["family"],
                "used_jev": classification["used_jev"],
                "dry_run": self.dry_run,
                "returncode": rc,
            }
            self._emit(event)
            actions.append(event)

        if not self.dry_run:
            state["updated_at"] = _utc_iso(now)
            _write_json_atomic(self.state_path, state)

        return {
            "ok": True,
            "scanned_prs": len(prs),
            "actions": actions,
            "dry_run": self.dry_run,
        }

    def run_daemon(self, *, max_iterations: int | None = None) -> list[dict[str, Any]]:
        """Run continuous CI triage polling loop until interrupted or ``max_iterations`` reached."""
        results: list[dict[str, Any]] = []
        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            results.append(self.run_once())
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            time.sleep(max(1, int(self.interval)))
        return results
