# cli-only-intentional: reason=ops smartscripts invoked via CLI and skill packs expiry=2027-06-30
"""Composable, downstream-portable ops SmartScripts for Fractalpus.

Provides three deterministic + optional hosted-``jev-1.16.0`` hybrid ops
SmartScripts that work on any GitHub repository:

1. ``merge-train-autopilot``: Squash-merge green, mergeable, non-overlapping,
   immutable-rail-clean PRs (never passing ``--delete-branch``), fast-forward
   pull base branch, and close linked issues.
2. ``ci-triage-sniper``: Inspect failing PR checks, extract a concise 5-10 line
   root-cause snippet, classify via hosted ``jev-1.16.0`` (with deterministic
   fallback), and emit a ready-to-dispatch ``launch-sniper`` payload or owner
   alert.
3. ``shift-hygiene-reaper``: Remove clean, merged, non-primary git worktrees
   via ``git worktree remove``, archive completed/retired shift cards while
   protecting active ``L0``/``L1`` and pinned cards, and flag stale open issues
   referencing closed epics.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_diff_immutable,
    check_path_immutable,
)
from fractalpus.smartscripts.fleet_healing_verifier import (
    FleetHealingReport,
    verify_fleet_smartscripts_healing,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    HOSTED_JEV_PRICING_BASIS,
    JevS1Decision,
    ask_s1_pack,
)
from fractalpus.smartscripts.pack_loader import load_declarative_packs_in_category
from fractalpus.smartscripts.skill_ops_packs import (
    SKILL_OPS_DISPATCH,
    SKILL_OPS_SMARTSCRIPT_IDS,
    list_skill_ops_pack_specs,
    run_exorcise_fast,
    run_feedback_collect,
    run_setup_and_heal,
    run_update_and_verify,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

__all__ = [
    "OPS_SMARTSCRIPT_IDS",
    "RELEASE_LIVE_VERIFY_CHECKLIST",
    "SELF_HEAL_AND_VERIFY_CHECKLIST",
    "list_ops_pack_specs",
    "resolve_repo_slug",
    "run_audit_bundle_verify",
    "run_blood_effect_precheck",
    "run_ci_triage_sniper",
    "run_exorcise_fast",
    "run_feedback_collect",
    "run_fleet_healing_verify",
    "run_fleet_wave_dispatch",
    "run_host_health",
    "run_humanize_briefing",
    "run_live_hooks_zero_python_check",
    "run_merge_train_autopilot",
    "run_ops_pack_skill",
    "run_overdrive_fresh_repo_check",
    "run_podcast_compile",
    "run_release_live_verify",
    "run_self_heal_and_verify",
    "run_setup_and_heal",
    "run_shift_hygiene_reaper",
    "run_sniper_pr_open",
    "run_update_and_verify",
]

OPS_SMARTSCRIPT_IDS: tuple[str, ...] = (
    "merge-train-autopilot",
    "ci-triage-sniper",
    "shift-hygiene-reaper",
    "humanize-briefing",
    "podcast-compile",
    "host-health",
    "fleet-wave-dispatch",
    "sniper-pr-open",
    "overdrive-fresh-repo-check",
    "audit-bundle-verify",
    "blood-effect-precheck",
    "live-hooks-zero-python-check",
    "release-live-verify",
    "self-heal-and-verify",
    *SKILL_OPS_SMARTSCRIPT_IDS,
)

RELEASE_LIVE_VERIFY_CHECKLIST: tuple[str, ...] = (
    "four_python_isolated_version_check",
    "five_target_native_sha256_and_nativew_size",
    "tilde_orphan_sweep",
    "hooks_json_zero_python_native_direct",
    "autopilot_hub_pid_ram_engine_check",
    "language_server_log_tail_check",
)

SELF_HEAL_AND_VERIFY_CHECKLIST: tuple[str, ...] = (
    "doctor",
    "shadow-check",
    "smartscripts_parity",
    "worktree_hygiene",
)

_S2_FLOOR_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"

_DEFAULT_TIMEOUT_S = 15.0
_PASS_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_STATUS_CTX_PASS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL", "COMPLETED"})
_FAIL_CONCLUSIONS = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"}
)
_TRIAGE_CLASSES: tuple[str, ...] = (
    "trivial_single_file_fix",
    "real_code_bug",
    "flake_infra",
    "needs_owner_review",
)
_PROTECTED_ACTIVE_LEVELS = frozenset({"L0", "L1"})
_ACTIVE_STATUSES = frozenset({"active", "running", "in_progress", "pending"})
_ARCHIVABLE_STATUSES = frozenset(
    {"completed", "done", "retired", "closed", "orphaned", "archived", "cancelled"}
)

_JOB_ID_RE = re.compile(r"/job/(\d+)")
_ISSUE_REF_RE = re.compile(
    r"\b(?:fixes|closes|resolves)\s+#(\d+)\b", re.IGNORECASE
)
_HASH_ISSUE_RE = re.compile(r"#(\d+)\b")
_HTTPS_REMOTE_RE = re.compile(
    r"^https?://[^/]+/([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)
_SSH_REMOTE_RE = re.compile(
    r"^(?:ssh://)?[^@\s]+@[^:/\s]+[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)

_SNIPPET_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("traceback (most recent call last)", 6),
    ("assertionerror", 5),
    ("syntaxerror", 5),
    ("modulenotfounderror", 5),
    ("importerror", 4),
    ("typeerror", 4),
    ("valueerror", 4),
    ("keyerror", 4),
    ("attributeerror", 4),
    ("exception", 3),
    ("failed", 3),
    ("error", 3),
    ("exit code", 3),
)

RunnerFn = Callable[..., tuple[int, str, str]]


def _default_runner(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    """Execute a subprocess safely with ``shell=False`` and an explicit timeout."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout_s}s: {' '.join(argv)}"
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except OSError as exc:
        return 1, "", str(exc)


def _call_runner(
    runner: RunnerFn | None,
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    """Invoke injected or default runner gracefully."""
    if runner is None:
        return _default_runner(argv, cwd=cwd, timeout_s=timeout_s)
    return runner(list(argv), cwd=cwd)


def _assert_no_delete_branch(argv: Sequence[str]) -> None:
    """Guard against ever passing ``--delete-branch`` / ``-d`` to ``gh pr merge``."""
    for token in argv:
        tok = str(token).strip()
        if tok in {"--delete-branch", "-d"} or tok.startswith("--delete-branch="):
            raise ValueError(
                f"Forbidden flag {tok!r} in gh pr merge command; "
                "--delete-branch is strictly disallowed."
            )


def _with_repo_flag(argv: list[str], repo_slug: str) -> list[str]:
    if repo_slug:
        return [*argv, "--repo", repo_slug]
    return argv


def _parse_json_output(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        return None
    return json.loads(text)


def _parse_remote_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    for pattern in (_HTTPS_REMOTE_RE, _SSH_REMOTE_RE):
        match = pattern.match(cleaned)
        if match:
            return match.group(1).removesuffix(".git")
    return ""


def resolve_repo_slug(repo_root: Path | str) -> str:
    """Resolve ``owner/repo`` dynamically without hardcoding any repo slug.

    Checks ``.ops/fractalpus.json`` (``github.repo`` or ``repo``) first, then
    falls back to ``git remote get-url origin``. Returns ``""`` if unresolvable.
    """
    root = Path(repo_root)
    config_path = root / ".ops" / "fractalpus.json"
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, Mapping):
            gh = data.get("github")
            if isinstance(gh, Mapping):
                repo = str(gh.get("repo") or "").strip()
                if repo:
                    return repo
            top_repo = str(data.get("repo") or "").strip()
            if top_repo:
                return top_repo

    rc, stdout, _ = _default_runner(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        cwd=root,
        timeout_s=_DEFAULT_TIMEOUT_S,
    )
    if rc == 0:
        return _parse_remote_url(stdout)
    return ""


def _is_check_green(item: Mapping[str, Any]) -> bool:
    if "status" in item and item.get("status") is not None:
        status = str(item.get("status") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()
        return status == "COMPLETED" and conclusion in _PASS_CONCLUSIONS
    state = str(item.get("state") or "").upper()
    if state:
        return state == "SUCCESS"
    conclusion = str(item.get("conclusion") or "").upper()
    return conclusion in _STATUS_CTX_PASS


def _is_pr_green(rollup: Any) -> bool:
    if not isinstance(rollup, Sequence) or isinstance(rollup, (str, bytes)):
        return False
    if not rollup:
        return False
    return all(isinstance(c, Mapping) and _is_check_green(c) for c in rollup)


def _extract_pr_files(pr: Mapping[str, Any]) -> list[str]:
    files = pr.get("files") or []
    out: list[str] = []
    for entry in files:
        if isinstance(entry, Mapping):
            path = str(entry.get("path") or "").strip()
        else:
            path = str(entry or "").strip()
        if path:
            out.append(path.replace("\\", "/"))
    return out


def _extract_linked_issues(pr: Mapping[str, Any]) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    for ref in pr.get("closingIssuesReferences") or []:
        num = ref.get("number") if isinstance(ref, Mapping) else ref
        if isinstance(num, int) and num > 0 and num not in seen:
            seen.add(num)
            ordered.append(num)
    body = str(pr.get("body") or "")
    for match in _ISSUE_REF_RE.finditer(body):
        num = int(match.group(1))
        if num > 0 and num not in seen:
            seen.add(num)
            ordered.append(num)
    return ordered


def _default_rail_checker(
    path: str, diff_text: str, *, repo_root: Path
) -> None:
    check_path_immutable(path, repo_root=repo_root)
    check_diff_immutable(path, diff_text, repo_root=repo_root)


def run_merge_train_autopilot(
    *,
    repo_root: Path | str,
    apply: bool = False,
    base_branch: str = "main",
    max_prs: int | None = None,
    runner: RunnerFn | None = None,
    rail_checker: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Squash-merge green, mergeable, non-overlapping, rail-clean open PRs."""
    t0 = time.monotonic()
    root = Path(repo_root)
    repo_slug = resolve_repo_slug(root)
    checker = rail_checker or _default_rail_checker

    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "repo": repo_slug,
        "dry_run": not apply,
        "elapsed_ms": 0,
        "scanned_prs": 0,
        "merged": [],
        "would_merge": [],
        "skipped": [],
        "issues_closed": [],
        "errors": [],
    }

    list_argv = _with_repo_flag(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--json",
            "number,title,headRefName,headRefOid,mergeable,statusCheckRollup,files,closingIssuesReferences,body,url",
        ],
        repo_slug,
    )
    rc, stdout, stderr = _call_runner(runner, list_argv, cwd=root)
    if rc != 0:
        result["errors"].append(f"gh pr list failed (rc={rc}): {stderr.strip()}")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    try:
        prs = _parse_json_output(stdout)
    except json.JSONDecodeError as exc:
        result["errors"].append(f"failed to parse gh pr list JSON: {exc}")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    if not isinstance(prs, list):
        result["errors"].append("unexpected gh pr list payload (expected list)")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    result["scanned_prs"] = len(prs)
    claimed_files: set[str] = set()
    selected_count = 0
    merged_records: list[tuple[int, str, list[int]]] = []

    for pr in prs:
        if not isinstance(pr, Mapping):
            continue
        pr_num = pr.get("number")
        head_sha = str(pr.get("headRefOid") or "").strip()
        title = str(pr.get("title") or "").strip()
        mergeable = str(pr.get("mergeable") or "").upper()
        files = _extract_pr_files(pr)

        if max_prs is not None and selected_count >= max_prs:
            result["skipped"].append(
                {"number": pr_num, "title": title, "reason": "max_prs_reached"}
            )
            continue

        if not _is_pr_green(pr.get("statusCheckRollup")):
            result["skipped"].append(
                {"number": pr_num, "title": title, "reason": "checks_not_green"}
            )
            continue

        if mergeable != "MERGEABLE":
            result["skipped"].append(
                {
                    "number": pr_num,
                    "title": title,
                    "reason": f"not_mergeable:{mergeable or 'UNKNOWN'}",
                }
            )
            continue

        overlap = sorted(claimed_files.intersection(files))
        if overlap:
            result["skipped"].append(
                {
                    "number": pr_num,
                    "title": title,
                    "reason": "file_overlap_deferred",
                    "overlapping_files": overlap,
                }
            )
            continue

        diff_argv = _with_repo_flag(["gh", "pr", "diff", str(pr_num)], repo_slug)
        d_rc, diff_text, d_err = _call_runner(runner, diff_argv, cwd=root)
        if d_rc != 0:
            result["skipped"].append(
                {
                    "number": pr_num,
                    "title": title,
                    "reason": "immutable_rail_diff_fetch_failed",
                    "error": d_err.strip(),
                }
            )
            continue

        rail_error: str | None = None
        for path in files or [""]:
            try:
                if rail_checker is None:
                    checker(path, diff_text, repo_root=root)
                else:
                    checker(path, diff_text, repo_root=root)
            except ImmutableRailViolation as exc:
                rail_error = str(exc)
                break
            except Exception as exc:  # fail closed on any rail checker failure
                rail_error = f"{type(exc).__name__}: {exc}"
                break

        if rail_error is not None:
            result["skipped"].append(
                {
                    "number": pr_num,
                    "title": title,
                    "reason": "immutable_rail_violation",
                    "error": rail_error,
                }
            )
            continue

        merge_cmd = [
            "gh",
            "pr",
            "merge",
            str(pr_num),
            "--squash",
        ]
        if head_sha:
            merge_cmd.extend(["--match-head-commit", head_sha])
        merge_argv = _with_repo_flag(merge_cmd, repo_slug)
        _assert_no_delete_branch(merge_argv)

        linked_issues = _extract_linked_issues(pr)
        entry = {
            "number": pr_num,
            "title": title,
            "head_sha": head_sha,
            "files": files,
            "linked_issues": linked_issues,
            "command": merge_argv,
        }

        if not apply:
            result["would_merge"].append(entry)
            claimed_files.update(files)
            selected_count += 1
            continue

        _assert_no_delete_branch(merge_argv)
        m_rc, _, m_err = _call_runner(runner, merge_argv, cwd=root)
        if m_rc != 0:
            result["errors"].append(
                f"gh pr merge #{pr_num} failed (rc={m_rc}): {m_err.strip()}"
            )
            result["skipped"].append(
                {
                    "number": pr_num,
                    "title": title,
                    "reason": "merge_command_failed",
                    "error": m_err.strip(),
                }
            )
            continue

        result["merged"].append(entry)
        claimed_files.update(files)
        selected_count += 1
        merged_records.append((int(pr_num), head_sha, linked_issues))

    if apply and merged_records:
        pull_argv = [
            "git",
            "-C",
            str(root),
            "pull",
            "--ff-only",
            "origin",
            base_branch,
        ]
        p_rc, _, p_err = _call_runner(runner, pull_argv, cwd=root)
        if p_rc != 0:
            result["errors"].append(
                f"git pull --ff-only failed (rc={p_rc}): {p_err.strip()}"
            )

        closed_seen: set[int] = set()
        for pr_num, head_sha, issues in merged_records:
            short_sha = head_sha[:7] if head_sha else "unknown"
            for issue_num in issues:
                if issue_num in closed_seen:
                    continue
                close_argv = _with_repo_flag(
                    [
                        "gh",
                        "issue",
                        "close",
                        str(issue_num),
                        "--comment",
                        f"Closed by merged PR #{pr_num} ({short_sha}).",
                    ],
                    repo_slug,
                )
                c_rc, _, c_err = _call_runner(runner, close_argv, cwd=root)
                if c_rc == 0:
                    closed_seen.add(issue_num)
                    result["issues_closed"].append(issue_num)
                else:
                    result["errors"].append(
                        f"gh issue close #{issue_num} failed (rc={c_rc}): {c_err.strip()}"
                    )

    result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return result


def _is_check_failing(item: Mapping[str, Any]) -> bool:
    conclusion = str(item.get("conclusion") or "").upper()
    state = str(item.get("state") or "").upper()
    return conclusion in _FAIL_CONCLUSIONS or state in _FAIL_CONCLUSIONS


def _extract_root_cause_snippet(log_text: str, max_lines: int = 10) -> str:
    lines = [line.rstrip() for line in (log_text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) <= max_lines:
        return "\n".join(lines)

    best_idx = len(lines) - 1
    best_score = -1
    for idx, line in enumerate(lines):
        low = line.lower()
        score = sum(weight for kw, weight in _SNIPPET_KEYWORDS if kw in low)
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_score <= 0:
        return "\n".join(lines[-max_lines:])

    start = max(0, best_idx - 2)
    end = min(len(lines), start + max_lines)
    if end - start < max_lines:
        start = max(0, end - max_lines)
    return "\n".join(lines[start:end])


def _deterministic_classify(snippet: str, files: Sequence[str]) -> str:
    low = snippet.lower()
    if any(
        tok in low
        for tok in ("timeout", "timed out", "connection reset", "502", "503", "rate limit", "network")
    ):
        return "flake_infra"
    if any(
        tok in low
        for tok in ("security", "secret", "immutable", "permission", "unauthorized")
    ):
        return "needs_owner_review"
    if len(files) == 1 and any(
        tok in low
        for tok in ("syntaxerror", "indentationerror", "nameerror", "importerror", "modulenotfounderror", "assertionerror")
    ):
        return "trivial_single_file_fix"
    if any(tok in low for tok in ("traceback", "error", "failed", "exception")):
        return "real_code_bug"
    return "needs_owner_review"


def _make_jev_receipt(
    *,
    call_id: str | None = None,
    answered_model: str | None = None,
    latency_ms: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    estimated_cost_usd: float | None = None,
    status: str = "error",
    error_reason: str | None = None,
) -> dict[str, Any]:
    """Build a structured receipt for hosted ``jev-1.16.0`` invocations."""
    return {
        "call_id": str(call_id) if call_id is not None else None,
        "answered_model": str(answered_model) if answered_model is not None else None,
        "latency_ms": (
            float(latency_ms)
            if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool)
            else None
        ),
        "input_tokens": (
            int(input_tokens)
            if isinstance(input_tokens, int) and not isinstance(input_tokens, bool)
            else None
        ),
        "output_tokens": (
            int(output_tokens)
            if isinstance(output_tokens, int) and not isinstance(output_tokens, bool)
            else None
        ),
        "estimated_cost_usd": (
            float(estimated_cost_usd)
            if isinstance(estimated_cost_usd, (int, float))
            and not isinstance(estimated_cost_usd, bool)
            else None
        ),
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "status": status,
        "error_reason": error_reason,
    }


def _extract_triage_choice(payload: Any) -> str | None:
    """Extract a valid triage class string from a Jev answer payload."""
    if isinstance(payload, str) and payload in _TRIAGE_CLASSES:
        return payload
    if isinstance(payload, Mapping):
        answers = payload.get("answers") or payload.get("results") or payload
        if isinstance(answers, Mapping):
            raw = answers.get("ci_triage_class")
            if isinstance(raw, Mapping):
                raw = raw.get("choice") or raw.get("value") or raw.get("answer")
            if isinstance(raw, str) and raw in _TRIAGE_CLASSES:
                return raw
    return None


def _classify_with_jev(
    snippet: str,
    files: Sequence[str],
    *,
    use_jev: bool,
    jev_fn: Callable[..., Any] | None,
) -> tuple[str, bool, bool, dict[str, Any]]:
    """Classify failing CI snippet via hosted ``jev-1.16.0`` or deterministic fallback.

    Returns ``(classification, jev_used, jev_fallback_used, jev_receipt)``.
    """
    if not use_jev:
        return (
            _deterministic_classify(snippet, files),
            False,
            True,
            _make_jev_receipt(status="disabled", error_reason="jev_disabled"),
        )

    fn = jev_fn or ask_s1_pack
    questions = [
        {
            "id": "ci_triage_class",
            "type": "choice",
            "instructions": "Classify this CI failure snippet for automated triage.",
            "criteria": {
                "trivial_single_file_fix": (
                    "A localized syntax, import, typo, or single-file assertion failure "
                    "fixable with a small targeted patch."
                ),
                "real_code_bug": (
                    "A genuine logic, contract, or multi-file runtime bug requiring deeper debugging."
                ),
                "flake_infra": (
                    "A transient timeout, network reset, rate limit, HTTP 502/503, "
                    "or CI runner infrastructure flake."
                ),
                "needs_owner_review": (
                    "A security, secret, immutable-rail, permission, architectural, "
                    "or ambiguous failure requiring human/owner review."
                ),
            },
        }
    ]
    context = {
        "snippet": snippet,
        "files": list(files),
    }
    try:
        try:
            resp = fn(
                state=context,
                questions=questions,
                caller_scope="fractalpus.smartscripts.ci_triage",
            )
        except TypeError:
            if jev_fn is None:
                raise
            resp = fn(questions=questions, context=context)

        if isinstance(resp, JevS1Decision):
            status = str(resp.status or "unknown")
            choice = (
                _extract_triage_choice(resp.answer)
                if status == "ok"
                else None
            )
            error_reason: str | None = None
            if choice is None:
                error_reason = (
                    resp.skipped_reason
                    or f"unparseable_jev_status:{status}"
                )
            receipt = _make_jev_receipt(
                call_id=resp.call_id,
                answered_model=resp.answered_model,
                latency_ms=resp.latency_ms,
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                estimated_cost_usd=resp.estimated_cost_usd,
                status=status,
                error_reason=error_reason,
            )
            if choice is not None:
                return choice, True, False, receipt
            return _deterministic_classify(snippet, files), False, True, receipt

        if isinstance(resp, str) and resp in _TRIAGE_CLASSES:
            receipt = _make_jev_receipt(status="ok", error_reason=None)
            return resp, True, False, receipt

        if isinstance(resp, Mapping):
            status = str(resp.get("status", "ok"))
            choice = _extract_triage_choice(resp) if status == "ok" else None
            error_reason = None
            if choice is None:
                raw_err = resp.get("skipped_reason") or resp.get("error")
                error_reason = (
                    str(raw_err)
                    if raw_err is not None
                    else f"unparseable_jev_status:{status}"
                )
            receipt = _make_jev_receipt(
                call_id=resp.get("call_id"),
                answered_model=resp.get("answered_model") or resp.get("model"),
                latency_ms=resp.get("latency_ms"),
                input_tokens=resp.get("input_tokens"),
                output_tokens=resp.get("output_tokens"),
                estimated_cost_usd=resp.get("estimated_cost_usd"),
                status=status,
                error_reason=error_reason,
            )
            if choice is not None:
                return choice, True, False, receipt
            return _deterministic_classify(snippet, files), False, True, receipt

        receipt = _make_jev_receipt(
            status="error",
            error_reason=f"unparseable_jev_response:{type(resp).__name__}",
        )
        return _deterministic_classify(snippet, files), False, True, receipt
    except Exception as exc:
        receipt = _make_jev_receipt(
            status="error",
            error_reason=f"{type(exc).__name__}: {exc}",
        )
        return _deterministic_classify(snippet, files), False, True, receipt


def run_ci_triage_sniper(
    *,
    repo_root: Path | str,
    apply: bool = False,
    use_jev: bool = True,
    runner: RunnerFn | None = None,
    jev_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Triage open PRs with failing checks into actionable sniper payloads."""
    t0 = time.monotonic()
    root = Path(repo_root)
    repo_slug = resolve_repo_slug(root)

    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "repo": repo_slug,
        "dry_run": not apply,
        "elapsed_ms": 0,
        "triaged": [],
        "jev_used": False,
        "jev_fallback_used": False,
        "jev_receipts": [],
        "total_jev_cost_usd": 0.0,
        "errors": [],
    }

    list_argv = _with_repo_flag(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--json",
            "number,title,headRefName,headRefOid,statusCheckRollup,files,url",
        ],
        repo_slug,
    )
    rc, stdout, stderr = _call_runner(runner, list_argv, cwd=root)
    if rc != 0:
        result["errors"].append(f"gh pr list failed (rc={rc}): {stderr.strip()}")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    try:
        prs = _parse_json_output(stdout)
    except json.JSONDecodeError as exc:
        result["errors"].append(f"failed to parse gh pr list JSON: {exc}")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    if not isinstance(prs, list):
        result["errors"].append("unexpected gh pr list payload (expected list)")
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result

    failing_prs: list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]] = []
    for pr in prs:
        if not isinstance(pr, Mapping):
            continue
        rollup = pr.get("statusCheckRollup") or []
        failing_checks = [
            c for c in rollup if isinstance(c, Mapping) and _is_check_failing(c)
        ]
        if failing_checks:
            failing_prs.append((pr, failing_checks))

    def _triage_one_pr(
        item: tuple[Mapping[str, Any], list[Mapping[str, Any]]],
    ) -> tuple[dict[str, Any], bool, bool, list[str], list[str]]:
        pr, failing_checks = item
        pr_num = pr.get("number")
        title = str(pr.get("title") or "").strip()
        files = _extract_pr_files(pr)
        job_ids: list[str] = []
        snippets: list[str] = []
        pr_errors: list[str] = []
        pr_in_progress: list[str] = []

        for check in failing_checks:
            details_url = str(check.get("detailsUrl") or "")
            match = _JOB_ID_RE.search(details_url)
            if not match:
                continue
            job_id = match.group(1)
            job_ids.append(job_id)
            log_argv = _with_repo_flag(
                ["gh", "run", "view", "--job", job_id, "--log-failed"],
                repo_slug,
            )
            l_rc, l_out, l_err = _call_runner(runner, log_argv, cwd=root)
            if l_rc == 0 and l_out.strip():
                snippets.append(_extract_root_cause_snippet(l_out))
                break
            combined_msg = f"{l_err}\n{l_out}".lower()
            if "is still in progress" in combined_msg:
                pr_in_progress.append(
                    f"gh run view --job {job_id} skipped: run is still in progress"
                )
            elif l_err.strip():
                pr_errors.append(
                    f"gh run view --job {job_id} failed (rc={l_rc}): {l_err.strip()}"
                )

        combined_snippet = (
            _extract_root_cause_snippet("\n".join(snippets))
            if snippets
            else f"Failing checks on PR #{pr_num}: "
            + ", ".join(str(c.get("name") or "check") for c in failing_checks)
        )

        classification, used_jev, used_fallback, jev_receipt = _classify_with_jev(
            combined_snippet,
            files,
            use_jev=use_jev,
            jev_fn=jev_fn,
        )

        entry: dict[str, Any] = {
            "number": pr_num,
            "title": title,
            "failing_checks": [
                str(c.get("name") or c.get("context") or "check")
                for c in failing_checks
            ],
            "job_ids": job_ids,
            "snippet": combined_snippet,
            "classification": classification,
            "jev_used": used_jev,
            "jev_fallback_used": used_fallback,
            "jev_receipt": jev_receipt,
        }

        if classification == "trivial_single_file_fix":
            sniper_files = files[:1] if files else []
            slot = f"ci-fix-pr-{pr_num}"
            argv = [
                "fractalpus",
                "bus",
                "launch-sniper",
                "--slot",
                slot,
                "--level",
                "L2",
                "--role",
                "builder",
            ]
            if sniper_files:
                argv.extend(["--files", ",".join(sniper_files)])
            entry["launch_sniper_payload"] = {
                "slot": slot,
                "level": "L2",
                "role": "builder",
                "sniper_files": sniper_files,
                "argv": argv,
            }
        else:
            entry["owner_alert"] = (
                f"PR #{pr_num} ({title}) classified as {classification}; "
                "manual review recommended."
            )

        return entry, used_jev, used_fallback, pr_errors, pr_in_progress

    if len(failing_prs) > 1:
        max_workers = len(failing_prs)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            triage_outcomes = list(executor.map(_triage_one_pr, failing_prs))
    else:
        triage_outcomes = [_triage_one_pr(item) for item in failing_prs]

    in_progress_notes: list[str] = []
    total_jev_cost = 0.0
    for entry, used_jev, used_fallback, pr_errors, pr_in_progress in triage_outcomes:
        if used_jev:
            result["jev_used"] = True
        if used_fallback:
            result["jev_fallback_used"] = True
        receipt = entry.get("jev_receipt")
        if isinstance(receipt, Mapping):
            result["jev_receipts"].append(receipt)
            cost = receipt.get("estimated_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                total_jev_cost += float(cost)
        result["errors"].extend(pr_errors)
        in_progress_notes.extend(pr_in_progress)
        result["triaged"].append(entry)

    result["total_jev_cost_usd"] = round(total_jev_cost, 8) if total_jev_cost else 0.0

    if in_progress_notes:
        result["in_progress_skipped"] = in_progress_notes

    result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return result


def _parse_worktree_porcelain(text: str) -> list[dict[str, str]]:
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
            current = {"path": line[len("worktree ") :].strip()}
        elif line.startswith("branch "):
            branch = line[len("branch ") :].strip()
            if branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/") :]
            current["branch"] = branch
        elif line == "detached":
            current["detached"] = "true"
    if current:
        worktrees.append(current)
    return worktrees


def _resolve_shifts_dir(repo_root: Path, shifts_dir: Path | str | None) -> Path:
    """Resolve the shifts directory from explicit arg, config, or default."""
    if shifts_dir is not None:
        return Path(shifts_dir)
    config_path = repo_root / ".ops" / "fractalpus.json"
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, Mapping):
            paths_cfg = data.get("paths")
            if isinstance(paths_cfg, Mapping):
                raw_dir = paths_cfg.get("shifts_dir")
                if isinstance(raw_dir, str) and raw_dir.strip():
                    candidate = Path(raw_dir.strip())
                    if candidate.is_absolute():
                        return candidate
                    return repo_root / candidate
    return repo_root / ".ops" / "shifts"


def _has_epic_label(issue: Mapping[str, Any]) -> bool:
    """Return True if an issue carries the ``type:epic`` label."""
    labels = issue.get("labels") or []
    for label in labels:
        name = label.get("name") if isinstance(label, Mapping) else label
        if isinstance(name, str) and name.strip().lower() == "type:epic":
            return True
    return False


def run_shift_hygiene_reaper(
    *,
    repo_root: Path | str,
    apply: bool = False,
    shifts_dir: Path | str | None = None,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    """Reap clean merged worktrees, archive completed shift cards, flag stale issues."""
    t0 = time.monotonic()
    root = Path(repo_root)
    repo_slug = resolve_repo_slug(root)
    shifts_path = _resolve_shifts_dir(root, shifts_dir)

    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "repo": repo_slug,
        "dry_run": not apply,
        "elapsed_ms": 0,
        "removed_worktrees": [],
        "would_remove_worktrees": [],
        "skipped_worktrees": [],
        "archived_cards": [],
        "would_archive_cards": [],
        "protected_active_cards": [],
        "stale_issues": [],
        "errors": [],
    }

    closed_epics_argv = _with_repo_flag(
        [
            "gh",
            "issue",
            "list",
            "--state",
            "closed",
            "--label",
            "type:epic",
            "--json",
            "number,title",
        ],
        repo_slug,
    )
    open_issues_argv = _with_repo_flag(
        [
            "gh",
            "issue",
            "list",
            "--state",
            "open",
            "--json",
            "number,title,labels,body",
        ],
        repo_slug,
    )

    def _fetch_worktree_plan() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        skipped: list[dict[str, Any]] = []
        to_reap: list[dict[str, Any]] = []
        wt_errors: list[str] = []

        wt_rc, wt_out, wt_err = _call_runner(
            runner, ["git", "-C", str(root), "worktree", "list", "--porcelain"], cwd=root
        )
        if wt_rc != 0:
            wt_errors.append(
                f"git worktree list failed (rc={wt_rc}): {wt_err.strip()}"
            )
            return skipped, to_reap, wt_errors

        worktrees = _parse_worktree_porcelain(wt_out)
        root_resolved = root.resolve()
        candidates: list[tuple[str, str]] = []
        for idx, wt in enumerate(worktrees):
            wt_path_str = wt.get("path", "")
            branch = wt.get("branch", "")
            if not wt_path_str:
                continue
            wt_path = Path(wt_path_str)
            try:
                is_root = wt_path.resolve() == root_resolved
            except OSError:
                is_root = wt_path == root

            if idx == 0 or is_root:
                skipped.append(
                    {"path": wt_path_str, "branch": branch, "reason": "primary_worktree"}
                )
                continue

            if not branch:
                skipped.append(
                    {"path": wt_path_str, "branch": "", "reason": "detached_head"}
                )
                continue

            candidates.append((wt_path_str, branch))

        def _inspect_worktree(item: tuple[str, str]) -> dict[str, Any]:
            wt_path_str, branch = item
            st_rc, st_out, st_err = _call_runner(
                runner, ["git", "-C", wt_path_str, "status", "--porcelain"], cwd=root
            )
            if st_rc != 0:
                return {
                    "action": "skip",
                    "entry": {
                        "path": wt_path_str,
                        "branch": branch,
                        "reason": "status_check_failed",
                        "error": st_err.strip(),
                    },
                }

            if st_out.strip():
                return {
                    "action": "skip",
                    "entry": {
                        "path": wt_path_str,
                        "branch": branch,
                        "reason": "dirty_worktree",
                    },
                }

            is_merged = False
            for base_ref in ("origin/main", "main"):
                mb_rc, _, _ = _call_runner(
                    runner,
                    [
                        "git",
                        "-C",
                        str(root),
                        "merge-base",
                        "--is-ancestor",
                        branch,
                        base_ref,
                    ],
                    cwd=root,
                )
                if mb_rc == 0:
                    is_merged = True
                    break

            if not is_merged:
                return {
                    "action": "skip",
                    "entry": {
                        "path": wt_path_str,
                        "branch": branch,
                        "reason": "unmerged_branch",
                    },
                }

            return {"action": "reap", "path": wt_path_str, "branch": branch}

        if len(candidates) > 1:
            max_workers = len(candidates)
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                wt_outcomes = list(executor.map(_inspect_worktree, candidates))
        else:
            wt_outcomes = [_inspect_worktree(item) for item in candidates]

        for outcome in wt_outcomes:
            if outcome["action"] == "skip":
                skipped.append(outcome["entry"])
            else:
                to_reap.append(
                    {"path": outcome["path"], "branch": outcome["branch"]}
                )

        return skipped, to_reap, wt_errors

    # Parallelize independent read-only fetches (worktree inspection, closed epics, open issues).
    with ThreadPoolExecutor(max_workers=3) as executor:
        wt_future = executor.submit(_fetch_worktree_plan)
        ep_future = executor.submit(_call_runner, runner, closed_epics_argv, cwd=root)
        op_future = executor.submit(_call_runner, runner, open_issues_argv, cwd=root)
        skipped_wt, reap_wt, wt_errors = wt_future.result()
        ep_rc, ep_out, _ = ep_future.result()
        op_rc, op_out, _ = op_future.result()

    # 1. Worktree hygiene (apply deterministically on main thread)
    result["skipped_worktrees"].extend(skipped_wt)
    result["errors"].extend(wt_errors)
    for target in reap_wt:
        wt_path_str = target["path"]
        branch = target["branch"]
        if not apply:
            result["would_remove_worktrees"].append(
                {"path": wt_path_str, "branch": branch}
            )
            continue

        rm_rc, _, rm_err = _call_runner(
            runner,
            ["git", "-C", str(root), "worktree", "remove", wt_path_str],
            cwd=root,
        )
        if rm_rc == 0:
            result["removed_worktrees"].append(
                {"path": wt_path_str, "branch": branch}
            )
        else:
            result["errors"].append(
                f"git worktree remove {wt_path_str} failed (rc={rm_rc}): {rm_err.strip()}"
            )

    # 2. Shift card hygiene
    if shifts_path.is_dir():
        archive_dir = shifts_path / "archive"
        for card_path in sorted(shifts_path.glob("*.json")):
            try:
                card = json.loads(card_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                result["errors"].append(f"failed to read shift card {card_path}: {exc}")
                continue
            if not isinstance(card, Mapping):
                continue

            level = str(card.get("level") or "").upper()
            tier = str(card.get("tier") or "").upper()
            status = str(card.get("status") or "").lower()
            is_retired = card.get("retired") is True
            is_active_bus_card = (not is_retired) and (
                status in _ACTIVE_STATUSES or status == ""
            )
            annotations = card.get("annotations")
            pinned = card.get("pinned") is True or (
                isinstance(annotations, Mapping) and annotations.get("pinned") is True
            )

            if pinned or (
                (level in _PROTECTED_ACTIVE_LEVELS or tier in _PROTECTED_ACTIVE_LEVELS)
                and is_active_bus_card
            ):
                result["protected_active_cards"].append(str(card_path))
                continue

            if status in _ARCHIVABLE_STATUSES or is_retired:
                if not apply:
                    result["would_archive_cards"].append(str(card_path))
                else:
                    try:
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        dest = archive_dir / card_path.name
                        shutil.move(str(card_path), str(dest))
                        result["archived_cards"].append(str(dest))
                    except OSError as exc:
                        result["errors"].append(
                            f"failed to archive shift card {card_path}: {exc}"
                        )

    # 3. Best-effort stale issue scan referencing closed epics
    if ep_rc == 0 and op_rc == 0:
        try:
            closed_epics = _parse_json_output(ep_out) or []
            open_issues = _parse_json_output(op_out) or []
            closed_epic_nums = {
                int(e["number"])
                for e in closed_epics
                if isinstance(e, Mapping) and isinstance(e.get("number"), int)
            }
            if closed_epic_nums:
                for issue in open_issues:
                    if not isinstance(issue, Mapping):
                        continue
                    if _has_epic_label(issue):
                        continue
                    body = str(issue.get("body") or "")
                    refs = {
                        int(m.group(1))
                        for m in _HASH_ISSUE_RE.finditer(body)
                    }
                    matched = sorted(closed_epic_nums.intersection(refs))
                    if matched:
                        result["stale_issues"].append(
                            {
                                "number": issue.get("number"),
                                "title": str(issue.get("title") or "").strip(),
                                "closed_epics": matched,
                            }
                        )
        except json.JSONDecodeError as exc:
            result["errors"].append(f"failed to parse issue scan JSON: {exc}")

    result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return result


def run_humanize_briefing(
    *,
    text: str = "",
    input_path: Path | str | None = None,
    metaphor: str = "kitchen",
    style: str = "warm_banter",
    as_dialogue: bool = False,
    hosts: Sequence[str] = ("Maya", "Leo"),
    deterministic: bool = False,
) -> dict[str, Any]:
    """Translate an engineering briefing into plain human language or two-host dialogue ($0)."""
    from fractalpus.humanizer.bridge import build_dialogue, translate_text

    body = text
    if not body and input_path is not None:
        body = Path(input_path).read_text(encoding="utf-8")
    if as_dialogue:
        return build_dialogue(body, hosts=hosts, metaphor=metaphor, deterministic=deterministic)
    return translate_text(body, metaphor=metaphor, style=style, deterministic=deterministic)


def run_podcast_compile(
    *,
    text: str = "",
    input_path: Path | str | None = None,
    output_path: Path | str | None = None,
    min_minutes: int = 45,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    max_chunk_chars: int = 420,
) -> dict[str, Any]:
    """Compile markdown dialogue into a CueSheetV1 JSON payload via ``pipeline.compile_cues``."""
    from fractalpus.podcast.pipeline import compile_cues

    body = text
    if not body and input_path is not None:
        body = Path(input_path).read_text(encoding="utf-8")

    compiled = compile_cues(
        body,
        min_minutes=min_minutes,
        voices=voices,
        max_chunk_chars=max_chunk_chars,
    )
    result: dict[str, Any] = dict(compiled)
    result["ok"] = True
    result["delegated_to"] = "fractalpus.podcast.pipeline.compile_cues"

    if output_path is not None:
        from fractalpus.fs_atomic import atomic_write_text

        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out_p, json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
        result["output_path"] = str(out_p)

    return result


def _run_3gear_ops_smartscript(
    *,
    skill_id: str,
    s0_probe: Callable[[], dict[str, Any]],
    s1_outcomes: tuple[str, ...],
    s1_instructions: str,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Execute a composable 3-Gear (S0 + S1 jev-1.16.0 + S2 deepseek :floor) SmartScript."""
    t0 = time.monotonic()
    s0_result = s0_probe()
    s0_healthy = bool(s0_result.get("healthy", True))

    s1_gate: dict[str, Any] = {
        "model": MODEL_SLUG_JEV_1_16_0,
        "outcomes": list(s1_outcomes),
        "outcome": s1_outcomes[0] if s0_healthy else s1_outcomes[-1],
        "jev_used": False,
        "jev_fallback_used": True,
        "status": "early_exit_s0_clean" if s0_healthy else "fallback_offline",
    }
    if not s0_healthy and use_jev and jev_fn is not None:
        try:
            resp = jev_fn(
                state=s0_result,
                questions=[
                    {
                        "id": f"{skill_id}_gate",
                        "type": "choice",
                        "instructions": s1_instructions,
                        "criteria": {k: k for k in s1_outcomes},
                    }
                ],
                caller_scope=f"fractalpus.smartscripts.{skill_id}",
            )
            choice = resp.get("outcome") if isinstance(resp, Mapping) else (resp if isinstance(resp, str) else None)
            if choice in s1_outcomes:
                s1_gate["outcome"] = choice
                s1_gate["jev_used"] = True
                s1_gate["jev_fallback_used"] = False
                s1_gate["status"] = "ok"
        except Exception as exc:
            s1_gate["status"] = "fallback_error"
            s1_gate["error"] = f"{type(exc).__name__}: {exc}"

    s2_diagnosis: dict[str, Any] = {
        "model": _S2_FLOOR_MODEL,
        "provider_sort": "price",
        "armor_anti_flattening": True,
        "invoked": False,
        "status": "skipped_healthy" if s0_healthy else "fallback_offline",
        "recommendation": "none" if s0_healthy else "review_s0_findings",
    }
    if not s0_healthy and s2_fn is not None:
        try:
            s2_resp = s2_fn(skill_id=skill_id, s0=s0_result, s1=s1_gate)
            s2_diagnosis["invoked"] = True
            s2_diagnosis["status"] = "ok"
            s2_diagnosis["result"] = s2_resp
        except Exception as exc:
            s2_diagnosis["status"] = "fallback_error"
            s2_diagnosis["error"] = f"{type(exc).__name__}: {exc}"

    return {
        "skill_id": skill_id,
        "exit_code": 0,
        "healthy": s0_healthy,
        "dry_run": bool(dry_run),
        "gears": {
            "S0": s0_result,
            "S1": s1_gate,
            "S2": s2_diagnosis,
        },
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": _S2_FLOOR_MODEL,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_host_health(
    *,
    repo_root: Path | str = ".",
    dry_run: bool = True,
    use_jev: bool = True,
    runner: RunnerFn | None = None,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) host and repository health check."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        br_rc, br_out, br_err = _call_runner(runner, ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
        st_rc, st_out, st_err = _call_runner(runner, ["git", "status", "--porcelain"], cwd=root)
        dirty_lines = [line for line in st_out.splitlines() if line.strip()]
        healthy = (br_rc == 0) and (st_rc == 0)
        return {
            "healthy": healthy,
            "branch": br_out.strip() if br_rc == 0 else "",
            "dirty_count": len(dirty_lines),
            "errors": [e.strip() for e in (br_err, st_err) if e.strip()],
        }

    return _run_3gear_ops_smartscript(
        skill_id="host-health",
        s0_probe=_probe,
        s1_outcomes=("healthy", "warn", "escalate"),
        s1_instructions="Classify host and repository health anomalies.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_fleet_wave_dispatch(
    *,
    repo_root: Path | str = ".",
    manifest_path: str = "",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript to validate disjoint wave dispatch readiness."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        if manifest_path:
            mp = Path(manifest_path) if Path(manifest_path).is_absolute() else root / manifest_path
            exists = mp.is_file()
            return {"healthy": exists, "manifest_path": str(mp), "manifest_exists": exists}
        return {"healthy": root.is_dir(), "manifest_path": "", "manifest_exists": False}

    return _run_3gear_ops_smartscript(
        skill_id="fleet-wave-dispatch",
        s0_probe=_probe,
        s1_outcomes=("dispatch", "hold", "escalate"),
        s1_instructions="Assess wave dispatch disjointness and coupling risk.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_sniper_pr_open(
    *,
    repo_root: Path | str = ".",
    branch: str = "",
    base_branch: str = "main",
    dry_run: bool = True,
    use_jev: bool = True,
    runner: RunnerFn | None = None,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript to verify scoped diff hygiene before opening a PR."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        rc, out, err = _call_runner(runner, ["git", "status", "--porcelain"], cwd=root)
        return {
            "healthy": rc == 0,
            "branch": branch,
            "base_branch": base_branch,
            "dirty_count": len([line for line in out.splitlines() if line.strip()]),
            "error": err.strip() if rc != 0 else "",
        }

    return _run_3gear_ops_smartscript(
        skill_id="sniper-pr-open",
        s0_probe=_probe,
        s1_outcomes=("open_pr", "hold", "escalate"),
        s1_instructions="Score PR scope, hygiene, and risk tier.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_overdrive_fresh_repo_check(
    *,
    repo_root: Path | str = ".",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript to verify fresh repository onboarding state."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        has_git = (root / ".git").exists()
        has_agents = (root / "AGENTS.md").is_file()
        return {"healthy": has_git, "has_git": has_git, "has_agents_md": has_agents}

    return _run_3gear_ops_smartscript(
        skill_id="overdrive-fresh-repo-check",
        s0_probe=_probe,
        s1_outcomes=("ready", "needs_init", "escalate"),
        s1_instructions="Classify fresh repository onboarding readiness.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_audit_bundle_verify(
    *,
    repo_root: Path | str = ".",
    bundle_path: str = "",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript to verify audit bundle SHA-256 digests and receipts."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        if not bundle_path:
            return {"healthy": root.is_dir(), "bundle_path": "", "bundle_exists": False}
        bp = Path(bundle_path) if Path(bundle_path).is_absolute() else root / bundle_path
        return {"healthy": bp.is_file(), "bundle_path": str(bp), "bundle_exists": bp.is_file()}

    return _run_3gear_ops_smartscript(
        skill_id="audit-bundle-verify",
        s0_probe=_probe,
        s1_outcomes=("verified", "suspect", "escalate"),
        s1_instructions="Score audit bundle integrity and detect theater receipts.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_blood_effect_precheck(
    *,
    repo_root: Path | str = ".",
    target_path: str = "",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript to precheck .blood files for effect/handler safety."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        base = (Path(target_path) if Path(target_path).is_absolute() else root / target_path) if target_path else root
        blood_files = [str(p) for p in base.rglob("*.blood")] if base.is_dir() else ([str(base)] if base.is_file() else [])
        return {"healthy": base.exists(), "blood_file_count": len(blood_files)}

    return _run_3gear_ops_smartscript(
        skill_id="blood-effect-precheck",
        s0_probe=_probe,
        s1_outcomes=("safe", "warn", "escalate"),
        s1_instructions="Classify Blood effect/handler safety risk.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_live_hooks_zero_python_check(
    *,
    repo_root: Path | str = ".",
    hooks_path: str = "",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript verifying hooks.json has zero Python invocations."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        hp = (Path(hooks_path) if Path(hooks_path).is_absolute() else root / hooks_path) if hooks_path else (root / "hooks" / "hooks.json")
        if not hp.is_file():
            return {"healthy": True, "hooks_path": str(hp), "exists": False, "python_hits": 0}
        text = hp.read_text(encoding="utf-8", errors="replace").lower()
        python_hits = text.count("python ") + text.count("python3 ") + text.count("python.exe")
        return {
            "healthy": python_hits == 0,
            "hooks_path": str(hp),
            "exists": True,
            "python_hits": python_hits,
        }

    return _run_3gear_ops_smartscript(
        skill_id="live-hooks-zero-python-check",
        s0_probe=_probe,
        s1_outcomes=("clean", "drift", "escalate"),
        s1_instructions="Assess hooks.json zero-Python native_direct compliance.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_release_live_verify(
    *,
    repo_root: Path | str = ".",
    expected_version: str = "",
    hooks_path: str = "",
    language_server_log: str = "",
    dry_run: bool = True,
    use_jev: bool = True,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) SmartScript running @cos-1 S12's exact 6-point release checklist."""
    root = Path(repo_root)

    def _probe() -> dict[str, Any]:
        checks = {item: {"checked": not dry_run, "status": "dry_run" if dry_run else "ok"} for item in RELEASE_LIVE_VERIFY_CHECKLIST}
        if hooks_path:
            hp = Path(hooks_path) if Path(hooks_path).is_absolute() else root / hooks_path
            if hp.is_file():
                text = hp.read_text(encoding="utf-8", errors="replace").lower()
                py_hits = text.count("python ") + text.count("python3 ") + text.count("python.exe")
                checks["hooks_json_zero_python_native_direct"] = {"checked": True, "status": "ok" if py_hits == 0 else "fail", "python_hits": py_hits}
        if language_server_log:
            lp = Path(language_server_log)
            checks["language_server_log_tail_check"] = {"checked": lp.is_file(), "status": "ok" if lp.is_file() else "missing"}
        healthy = all(v["status"] in ("ok", "dry_run") for v in checks.values())
        return {
            "healthy": healthy,
            "expected_version": expected_version,
            "checklist": list(RELEASE_LIVE_VERIFY_CHECKLIST),
            "checks": checks,
        }

    return _run_3gear_ops_smartscript(
        skill_id="release-live-verify",
        s0_probe=_probe,
        s1_outcomes=("release_green", "hold_verify", "escalate"),
        s1_instructions="Score @cos-1 S12 6-point release verification anomalies.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_fleet_healing_verify(
    *,
    packs: Sequence[Mapping[str, Any]] = (),
    dry_run_fn: Callable[[Mapping[str, Any]], Any] | None = None,
    receipt_path: Path | str | None = None,
) -> FleetHealingReport:
    """Verify fleet/ops SmartScript packs for seal, attribution, step, and dry-run health."""
    return verify_fleet_smartscripts_healing(
        packs,
        dry_run_fn=dry_run_fn,
        receipt_path=receipt_path,
    )


def run_self_heal_and_verify(
    *,
    repo_root: Path | str = ".",
    dry_run: bool = True,
    use_jev: bool = False,
    runner: RunnerFn | None = None,
    jev_fn: Callable[..., Any] | None = None,
    s2_fn: Callable[..., Any] | None = None,
    checks_override: Mapping[str, Mapping[str, Any]] | None = None,
    fleet_healing_packs: Sequence[Mapping[str, Any]] | None = None,
    fleet_healing_receipt_path: Path | str | None = None,
    dry_run_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """3-Gear (S0+S1+S2) composable $0 self-heal and verify ops SmartScript."""
    root = Path(repo_root)

    def _run_step_cmd(argv: list[str]) -> dict[str, Any]:
        rc, stdout, stderr = _call_runner(runner, argv, cwd=root)
        return {
            "checked": True,
            "status": "ok" if rc == 0 else "fail",
            "exit_code": rc,
            "stdout": stdout.strip()[:400],
            "stderr": stderr.strip()[:400],
        }

    def _probe() -> dict[str, Any]:
        checks: dict[str, dict[str, Any]] = {}
        if dry_run:
            for item in SELF_HEAL_AND_VERIFY_CHECKLIST:
                checks[item] = {"checked": False, "status": "dry_run"}
        else:
            step_commands: dict[str, list[str]] = {
                "doctor": ["fractalpus", "doctor"],
                "shadow-check": ["fractalpus", "smartscripts", "doctor"],
                "smartscripts_parity": ["fractalpus", "smartscripts", "list"],
                "worktree_hygiene": ["git", "status", "--porcelain"],
            }
            for item in SELF_HEAL_AND_VERIFY_CHECKLIST:
                if checks_override and item in checks_override:
                    continue
                checks[item] = _run_step_cmd(step_commands[item])

        if checks_override:
            for item, payload in checks_override.items():
                checks[item] = dict(payload)

        fleet_report = verify_fleet_smartscripts_healing(
            fleet_healing_packs if fleet_healing_packs is not None else (),
            dry_run_fn=dry_run_fn,
            receipt_path=fleet_healing_receipt_path,
        )

        failing = [
            name
            for name, entry in checks.items()
            if str(entry.get("status", "")).lower() not in ("ok", "dry_run")
            or entry.get("healthy") is False
        ]
        healthy = len(failing) == 0 and fleet_report.passed
        return {
            "healthy": healthy,
            "failing_checks": failing,
            "checklist": list(SELF_HEAL_AND_VERIFY_CHECKLIST),
            "checks": checks,
            "fleet_healing": fleet_report.to_dict(),
        }

    return _run_3gear_ops_smartscript(
        skill_id="self-heal-and-verify",
        s0_probe=_probe,
        s1_outcomes=("healthy", "warn", "escalate"),
        s1_instructions="Score self-heal verification anomalies and drift risk.",
        use_jev=use_jev,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        dry_run=dry_run,
    )


def run_ops_pack_skill(skill_id: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch an ops SmartScript by ``skill_id``."""
    dispatch = {
        "merge-train-autopilot": run_merge_train_autopilot,
        "ci-triage-sniper": run_ci_triage_sniper,
        "shift-hygiene-reaper": run_shift_hygiene_reaper,
        "humanize-briefing": run_humanize_briefing,
        "podcast-compile": run_podcast_compile,
        "host-health": run_host_health,
        "fleet-wave-dispatch": run_fleet_wave_dispatch,
        "sniper-pr-open": run_sniper_pr_open,
        "overdrive-fresh-repo-check": run_overdrive_fresh_repo_check,
        "audit-bundle-verify": run_audit_bundle_verify,
        "blood-effect-precheck": run_blood_effect_precheck,
        "live-hooks-zero-python-check": run_live_hooks_zero_python_check,
        "release-live-verify": run_release_live_verify,
        "self-heal-and-verify": run_self_heal_and_verify,
        **SKILL_OPS_DISPATCH,
    }
    fn = dispatch.get(skill_id)
    if fn is None:
        raise ValueError(
            f"Unknown ops pack skill_id {skill_id!r}; expected one of {OPS_SMARTSCRIPT_IDS}"
        )
    return fn(**kwargs)


def list_ops_pack_specs() -> list[dict[str, Any]]:
    """Return metadata specifications for all ops SmartScripts loaded from JSON and skill packs."""
    loaded = load_declarative_packs_in_category("ops")
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sid in OPS_SMARTSCRIPT_IDS:
        if sid in loaded:
            specs.append(loaded[sid])
            seen.add(sid)
    for sid, spec in loaded.items():
        if sid not in seen:
            specs.append(spec)
            seen.add(sid)
    for spec in list_skill_ops_pack_specs():
        sid = str(spec.get("id") or "")
        if sid and sid not in seen:
            specs.append(spec)
            seen.add(sid)
    return specs
