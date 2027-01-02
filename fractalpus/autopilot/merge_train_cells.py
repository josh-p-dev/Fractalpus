"""Cohesive pure/helper cells extracted from merge_train_v2 (BH-16C Strangler-Fig)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.autopilot.merge_batch_planner import (
    DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    CommandRunner,
    PREligibilityResult,
    _append_jsonl,
    _default_runner,
    _record_merkle_custom,
    _utc_now_iso,
    normalize_release_version,
)
from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.specialization.jev_triage import (
    HostedJevTriageReceipt,
    triage_with_hosted_jev,
)


@dataclass
class MergeVerifyStageResult:
    """Structured outcome for a single stage of MergeVerifyPipeline."""

    stage: str
    passed: bool
    outcome: str
    reason: str = ""
    detail: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _load_jev_enabled_config(repo_dir: Path) -> bool:
    """Resolve ``jev.enabled`` from Fractalpus config (defaults to True)."""
    try:
        from fractalpus.config_loader import load_config

        cfg = load_config(repo_dir)
        jev_cfg = cfg.get("jev")
        if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
            return bool(jev_cfg["enabled"])
    except Exception:
        pass
    for candidate in (repo_dir / ".ops" / "fractalpus.json", repo_dir / "fractalpus.config.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                jev_cfg = data.get("jev") if isinstance(data, Mapping) else None
                if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
                    return bool(jev_cfg["enabled"])
            except Exception:
                continue
    return True


def _resolve_bon_mav_use_jev(
    repo_dir: Path,
    override: bool | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Dynamically resolve ``bon_mav_use_jev`` from config + ``JEV_API_KEY``.

    Honors explicit ``True``/``False`` overrides while defaulting ``None`` to
    auto-enable when ``jev.enabled`` is True and ``JEV_API_KEY`` is configured.
    """
    jev_enabled = _load_jev_enabled_config(repo_dir)
    api_key_present = bool((os.environ.get("JEV_API_KEY") or "").strip())
    if override is False:
        return False, {
            "override": False,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "explicit_false_override",
        }
    if override is True:
        return True, {
            "override": True,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": True,
            "reason": "explicit_true_override" if api_key_present else "explicit_true_missing_api_key",
        }
    if not jev_enabled:
        return False, {
            "override": None,
            "jev_enabled_config": False,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "jev_config_disabled",
        }
    if not api_key_present:
        return False, {
            "override": None,
            "jev_enabled_config": True,
            "jev_api_key_present": False,
            "resolved_use_jev": False,
            "reason": "jev_api_key_unconfigured",
        }
    return True, {
        "override": None,
        "jev_enabled_config": True,
        "jev_api_key_present": True,
        "resolved_use_jev": True,
        "reason": "auto_enabled",
    }


def _annotate_bon_mav_jev_telemetry(
    bon_mav_report: dict[str, Any],
    *,
    pr_ev: PREligibilityResult,
    diff_text: str,
    resolution: Mapping[str, Any],
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Attach honest scorer_backend, jev_receipt_id, and fallback telemetry."""
    verdicts = bon_mav_report.get("verdicts") or []
    report_backend = str(bon_mav_report.get("scorer_backend") or "").strip().lower()
    hosted_ran = report_backend in {"hosted_jev", "jev_live"} or any(
        isinstance(v, Mapping) and str(v.get("backend") or "").strip().lower() in {"hosted_jev", "jev_live"}
        for v in verdicts
    )
    if hosted_ran:
        receipt_id = str(bon_mav_report.get("jev_receipt_id") or bon_mav_report.get("receipt_id") or "").strip()
        if not receipt_id:
            for v in verdicts:
                if isinstance(v, Mapping):
                    cand = str(v.get("jev_receipt_id") or v.get("receipt_id") or "").strip()
                    if cand:
                        receipt_id = cand
                        break
        if not receipt_id:
            digest = hashlib.sha256(
                f"{pr_ev.pr_number}:{pr_ev.head_sha}:{diff_text}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:16]
            receipt_id = f"jev-mt-{digest}"
        bon_mav_report["scorer_backend"] = "hosted_jev"
        bon_mav_report["jev_receipt_id"] = receipt_id
        bon_mav_report["jev_fallback"] = False
        return "hosted_jev", receipt_id, None

    override = resolution.get("override")
    jev_enabled = bool(resolution.get("jev_enabled_config", True))
    api_key_present = bool(resolution.get("jev_api_key_present", False))
    if override is False:
        scorer_backend = "deterministic_explicit_off"
        telemetry: dict[str, Any] = {
            "jev_fallback": False,
            "reason": "explicit_false_override",
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": False,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    else:
        scorer_backend = "deterministic_fallback"
        if not jev_enabled and override is None:
            fb_reason = "jev_config_disabled"
        elif not api_key_present:
            fb_reason = "jev_api_key_unconfigured"
        else:
            fb_reason = "hosted_jev_unavailable_fallback"
        telemetry = {
            "jev_fallback": True,
            "reason": fb_reason,
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": override,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    bon_mav_report["scorer_backend"] = scorer_backend
    bon_mav_report["jev_receipt_id"] = None
    bon_mav_report["jev_fallback"] = bool(telemetry["jev_fallback"])
    bon_mav_report["jev_fallback_telemetry"] = telemetry
    return scorer_backend, None, telemetry


@dataclass
class MergeVerifyResult:
    """Aggregated fail-closed verification outcome across MergeVerifyPipeline."""

    approved: bool
    blocked_stage: str | None
    reason: str
    escalation_reason: str
    stages: dict[str, dict[str, Any]]
    bon_mav_report: dict[str, Any] | None = None
    phase4_result: dict[str, Any] | None = None
    visual_receipt: dict[str, Any] | None = None
    conflict_resolution: dict[str, Any] | None = None
    repair_packet: dict[str, Any] | None = None
    scorer_backend: str | None = None
    jev_receipt_id: str | None = None
    jev_fallback_telemetry: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class MergeCycleResult:
    """Structured receipt for a single MergeTrainDaemonV2 polling cycle."""

    timestamp: str
    duration_ms: float
    dry_run: bool
    scanned_count: int
    status: str = "completed"
    yielded_to_cos: dict[str, Any] | None = None
    merged_prs: list[int] = field(default_factory=list)
    planned_prs: list[int] = field(default_factory=list)
    skipped_prs: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    worktrees_removed: list[str] = field(default_factory=list)
    issues_closed: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    high_risk_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def triage_pr_with_hosted_jev(
    pr: Mapping[str, Any],
    *,
    enabled: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    ops_dir: Path | str | None = None,
    transport: Callable[..., Any] | None = None,
    triage_fn: Callable[..., Any] | None = None,
    endpoint_url: str | None = None,
    model_slug: str | None = None,
) -> dict[str, Any]:
    """Run hosted System-1 triage for a PR and return a verifiable receipt dict."""
    pr_number = int(pr.get("number") or pr.get("pr_number") or 0)
    title = str(pr.get("title") or "").strip()
    head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
    head_ref = str(pr.get("headRefName") or pr.get("head_ref") or "").strip()
    task_parts = [f"PR #{pr_number}" if pr_number else "PR"]
    if title:
        task_parts.append(title)
    if head_ref:
        task_parts.append(f"branch={head_ref}")
    if head_sha:
        task_parts.append(f"sha={head_sha[:12]}")
    task_text = " | ".join(task_parts)

    active_triage_fn = triage_fn or triage_with_hosted_jev
    receipt: HostedJevTriageReceipt = active_triage_fn(
        task_text,
        enabled=enabled,
        ops_dir=ops_dir,
        caller_scope="autopilot.merge_train_v2",
        transport=transport,
    )
    return {
        "pr_number": pr_number,
        "model_slug": getattr(receipt, "model_slug", model_slug or HOSTED_JEV_MODEL_ID),
        "endpoint_url": getattr(receipt, "endpoint_url", endpoint_url or HOSTED_JEV_ENDPOINT),
        "hosted_api": True,
        "local_only": False,
        "fail_closed": bool(receipt.fail_closed),
        "status": str(receipt.status),
        "fail_closed_reason": receipt.fail_closed_reason,
        "cost_provenance": str(receipt.cost_provenance),
        "receipt": receipt,
    }


@dataclass
class BranchCutReleaseResult:
    """Structured receipt for a Never-Freeze release/vX.Y.Z branch-cut."""

    timestamp: str
    version_tag: str
    bare_version: str
    branch_name: str
    worktree_path: str
    base_ref: str
    dry_run: bool
    pushed: bool = False
    tag_created: bool = False
    backport_pr_url: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class NeverFreezeBranchCutRelease:
    """Cut an isolated release/vX.Y.Z worktree & branch without freezing main."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        audit_log_path: Path | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        self.audit_log_path = audit_log_path or (self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl")
        self.runner: CommandRunner = runner or _default_runner

    def _resolve_base_ref(self) -> str:
        proc = self.runner(["git", "rev-parse", "--verify", "origin/main"], cwd=self.repo_dir)
        if proc.returncode == 0:
            return "origin/main"
        return "main"

    def execute(
        self,
        version: str,
        *,
        dry_run: bool = False,
        push: bool = True,
        open_backport_pr: bool = False,
        worktree_base: Path | str | None = None,
    ) -> BranchCutReleaseResult:
        tag, bare = normalize_release_version(version)
        branch_name = f"release/{tag}"
        base_dir = (
            Path(worktree_base).resolve()
            if worktree_base is not None
            else (self.repo_dir.parent / ".release-worktrees").resolve()
        )
        wt_path = base_dir / f"release-{tag}"
        base_ref = self._resolve_base_ref()

        result = BranchCutReleaseResult(
            timestamp=_utc_now_iso(),
            version_tag=tag,
            bare_version=bare,
            branch_name=branch_name,
            worktree_path=str(wt_path),
            base_ref=base_ref,
            dry_run=dry_run,
        )

        planned_steps = [
            {"step": "worktree_add", "cmd": ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref]},
            {"step": "sync_living_docs", "cmd": [sys.executable, "scripts/sync_living_docs.py"]},
            {"step": "check_release_parity", "cmd": [sys.executable, "scripts/check_release_parity.py", "--dry-run"]},
            {"step": "check_public_hygiene", "cmd": [sys.executable, "scripts/check_public_hygiene.py"]},
            {"step": "commit_release", "cmd": ["git", "commit", "-m", f"chore(release): cut {tag}"]},
            {"step": "tag_release", "cmd": ["git", "tag", "-a", tag, "-m", f"Release {tag}"]},
        ]
        if push:
            planned_steps.append({"step": "push_release", "cmd": ["git", "push", "origin", branch_name, tag]})
        if open_backport_pr:
            planned_steps.append(
                {
                    "step": "backport_pr",
                    "cmd": [
                        "gh",
                        "pr",
                        "create",
                        "--base",
                        "main",
                        "--head",
                        branch_name,
                        "--title",
                        f"chore(release): backport {tag} changelog & version files",
                        "--body",
                        f"Automated never-freeze backport from `{branch_name}`.",
                    ],
                }
            )

        if dry_run:
            result.steps = [{**s, "status": "planned"} for s in planned_steps]
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        wt_path.parent.mkdir(parents=True, exist_ok=True)
        add_proc = self.runner(
            ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref],
            cwd=self.repo_dir,
        )
        result.steps.append({"step": "worktree_add", "returncode": add_proc.returncode})
        if add_proc.returncode != 0:
            result.errors.append(f"git worktree add failed: {add_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        # Run optional release-prep scripts inside the isolated worktree (never touching main)
        for step_name, rel_script, extra_args in (
            ("sync_living_docs", "scripts/sync_living_docs.py", []),
            ("check_release_parity", "scripts/check_release_parity.py", ["--dry-run"]),
            ("check_public_hygiene", "scripts/check_public_hygiene.py", []),
        ):
            script_path = wt_path / rel_script
            if not script_path.is_file():
                result.steps.append({"step": step_name, "status": "skipped_missing"})
                continue
            proc = self.runner([sys.executable, str(script_path), *extra_args], cwd=wt_path)
            result.steps.append({"step": step_name, "returncode": proc.returncode})
            if proc.returncode != 0:
                result.errors.append(f"{step_name} failed ({proc.returncode}): {proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result

        # Stage and commit any generated release changes on release/vX.Y.Z
        status_proc = self.runner(["git", "status", "--porcelain"], cwd=wt_path)
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            self.runner(["git", "add", "-A"], cwd=wt_path)
            commit_proc = self.runner(
                ["git", "commit", "-m", f"chore(release): cut {tag}"],
                cwd=wt_path,
            )
            result.steps.append({"step": "commit_release", "returncode": commit_proc.returncode})
            if commit_proc.returncode != 0:
                result.errors.append(f"git commit failed: {commit_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
        else:
            result.steps.append({"step": "commit_release", "status": "clean_no_changes"})

        tag_proc = self.runner(
            ["git", "tag", "-a", tag, "-m", f"Release {tag}"],
            cwd=wt_path,
        )
        result.steps.append({"step": "tag_release", "returncode": tag_proc.returncode})
        if tag_proc.returncode != 0:
            result.errors.append(f"git tag failed: {tag_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result
        result.tag_created = True

        if push:
            push_proc = self.runner(
                ["git", "push", "origin", branch_name, tag],
                cwd=wt_path,
            )
            result.steps.append({"step": "push_release", "returncode": push_proc.returncode})
            if push_proc.returncode != 0:
                result.errors.append(f"git push failed: {push_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
            result.pushed = True

        if open_backport_pr:
            pr_proc = self.runner(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "main",
                    "--head",
                    branch_name,
                    "--title",
                    f"chore(release): backport {tag} changelog & version files",
                    "--body",
                    f"Automated never-freeze backport from `{branch_name}`.",
                ],
                cwd=wt_path,
            )
            result.steps.append({"step": "backport_pr", "returncode": pr_proc.returncode})
            if pr_proc.returncode == 0:
                result.backport_pr_url = pr_proc.stdout.strip()
            else:
                result.errors.append(f"gh pr create failed: {pr_proc.stderr.strip()}")

        if result.tag_created:
            _record_merkle_custom(
                self.repo_dir,
                actor="autopilot.release_cut",
                payload={
                    "event": "branch_cut_release",
                    "version_tag": tag,
                    "branch_name": branch_name,
                    "pushed": result.pushed,
                },
            )

        _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
        return result
