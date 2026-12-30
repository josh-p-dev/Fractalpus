"""1-Pass-Per-PR Pool Scheduler & Cross-Harness Dispatcher (Astra Peer Sniper Pool v2).

Enforces:
- Semantic diff-risk gating (zero wasted calls on doc-only/low-risk diffs).
- Strict 1-pass-per-PR cap backed by a persisted ledger (zero multi-pass churn).
- Parallel cross-harness scheduling with ZERO invented concurrency caps.
- Graceful degradation when ``codex`` CLI is unavailable.
- Receipt-verified witness scars separated from unverified findings.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.astra_pool.dispatcher import parse_astra_audit_report
from fractalpus.astra_pool_v2.risk import (
    DiffRiskAssessment,
    RiskTierPolicy,
    classify_diff_risk,
    collect_git_diff,
    resolve_risk_tier_policy,
)
from fractalpus.astra_pool_v2.witness import (
    UnverifiedFinding,
    WitnessScar,
    WitnessVerdict,
    WitnessVerificationResult,
    aggregate_witness_verdict,
    verify_astra_findings,
)
from fractalpus.infra.subprocess_util import (
    headless_subprocess_kwargs as windows_silent_subprocess_kwargs,
)


def resolve_peer_sniper_model(repo_root: Path | None = None) -> str:
    """Resolve the configured cross-family peer sniper model from SSOT config."""
    try:
        cfg_loader = load_plugin_script("config_loader")
        cfg = cfg_loader.load_config(repo_root)
        models = cfg.get("models") if isinstance(cfg, dict) else {}
        if isinstance(models, dict):
            slug = str(models.get("peer_sniper") or "").strip()
            if slug and not slug.lower().startswith("gemini"):
                return slug
    except (OSError, ValueError, KeyError, AttributeError, ImportError, TypeError):
        slug = ""
    try:
        portable = load_plugin_script("invoke_astra_portable")
        default_model = str(getattr(portable, "DEFAULT_MODEL", "") or "").strip()
        if default_model:
            return default_model
    except (OSError, ValueError, AttributeError, ImportError):
        return "gpt-6.3-astra"
    return "gpt-6.3-astra"


@dataclass(frozen=True)
class AuditReceipt:
    """Structured JSON receipt for a Cross-Harness Astra Peer Sniper Pool v2 audit."""

    pr_id: str
    head_sha: str
    diff_risk: DiffRiskAssessment
    pass_count: int
    status: str  # skipped_low_risk | skipped_one_pass_cap | audited | degraded_codex_unavailable
    model: str
    verified_scars: list[WitnessScar] = field(default_factory=list)
    unverified_findings: list[UnverifiedFinding] = field(default_factory=list)
    dry_run: bool = False
    degraded_reason: str = ""
    risk_policy: RiskTierPolicy | None = None
    witness_verdict: WitnessVerdict | None = None
    timestamp_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "2.0",
            "pr_id": self.pr_id,
            "head_sha": self.head_sha,
            "diff_risk": self.diff_risk.to_dict(),
            "pass_count": int(self.pass_count),
            "status": self.status,
            "model": self.model,
            "dry_run": bool(self.dry_run),
            "degraded_reason": self.degraded_reason,
            "risk_policy": self.risk_policy.to_dict() if self.risk_policy else None,
            "witness_verdict": self.witness_verdict.to_dict() if self.witness_verdict else None,
            "verified_scars": [s.to_dict() for s in self.verified_scars],
            "unverified_findings": [u.to_dict() for u in self.unverified_findings],
            "verified_scar_count": len(self.verified_scars),
            "unverified_finding_count": len(self.unverified_findings),
            "timestamp_utc": self.timestamp_utc,
        }


class OnePassLedger:
    """Persisted 1-pass-per-PR ledger preventing multi-pass Astra churn."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"schema_version": "2.0", "prs": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {"schema_version": "2.0", "prs": {}}
        if not isinstance(data, dict) or not isinstance(data.get("prs"), dict):
            return {"schema_version": "2.0", "prs": {}}
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp_path, self.path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def get_entry(self, pr_id: str) -> dict[str, Any] | None:
        with self._lock:
            prs = self._load().get("prs", {})
            entry = prs.get(str(pr_id))
            return dict(entry) if isinstance(entry, dict) else None

    def has_completed_pass(self, pr_id: str) -> bool:
        with self._lock:
            entry = self.get_entry(pr_id)
            return bool(entry and int(entry.get("pass_count", 0)) >= 1)

    def record_pass(self, receipt: AuditReceipt) -> int:
        with self._lock:
            data = self._load()
            prs = data.setdefault("prs", {})
            existing = prs.get(receipt.pr_id) if isinstance(prs.get(receipt.pr_id), dict) else {}
            new_count = int(existing.get("pass_count", 0)) + 1
            prs[receipt.pr_id] = {
                "pr_id": receipt.pr_id,
                "head_sha": receipt.head_sha,
                "pass_count": new_count,
                "status": receipt.status,
                "model": receipt.model,
                "verified_scar_count": len(receipt.verified_scars),
                "unverified_finding_count": len(receipt.unverified_findings),
                "timestamp_utc": receipt.timestamp_utc,
            }
            self._save(data)
            return new_count

    def summary(self) -> dict[str, Any]:
        with self._lock:
            prs = self._load().get("prs", {})
            return {
                "ledger_path": str(self.path),
                "audited_prs_count": len(prs),
                "prs": prs,
            }


def _discover_codex_exe() -> Path | None:
    try:
        portable = load_plugin_script("invoke_astra_portable")
        return Path(portable.discover_codex_exe()).resolve()
    except (OSError, ValueError, AttributeError, ImportError):
        return None


def _default_codex_runner(
    *,
    codex_exe: Path,
    repo_root: Path,
    model: str,
    prompt: str,
    effort: str = "medium",
    timeout_s: int = 300,
) -> list[dict[str, Any]]:
    """Invoke Codex CLI read-only and parse findings from the report."""
    portable = load_plugin_script("invoke_astra_portable")
    with tempfile.TemporaryDirectory() as tmp_dir:
        report_path = Path(tmp_dir) / "astra_v2_report.md"
        argv = portable.build_codex_argv(
            codex_exe=codex_exe,
            mode="audit",
            cwd=repo_root,
            model=model,
            effort=effort,
            output_path=report_path,
            images=[],
            strict_config=False,
            ephemeral=False,
            skip_git_repo_check=not (repo_root / ".git").exists(),
            review_base=None,
            review_commit=None,
            review_uncommitted=False,
            review_title=None,
            has_prompt=True,
        )
        proc = subprocess.run(
            argv,
            check=False,
            cwd=repo_root,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
        report_text = (
            report_path.read_text(encoding="utf-8-sig", errors="replace")
            if report_path.is_file()
            else (proc.stdout or "")
        )
        parsed = parse_astra_audit_report(report_text, exit_code=proc.returncode)
        return list(parsed.get("findings") or [])


class AstraPoolV2:
    """Cross-Harness Astra Peer Sniper Pool v2 coordinator."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        ledger_path: str | Path | None = None,
        model: str | None = None,
        codex_discover: Callable[[], Path | None] | None = None,
        codex_runner: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
        jev_scorer: Callable[[Sequence[str], str], Mapping[str, Any] | None] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        default_ledger = self.repo_root / ".ops" / "astra_pool_v2" / "one_pass_ledger.json"
        self.ledger = OnePassLedger(ledger_path or default_ledger)
        self.model = model or resolve_peer_sniper_model(self.repo_root)
        self._codex_discover = codex_discover or _discover_codex_exe
        self._codex_runner = codex_runner or _default_codex_runner
        self._jev_scorer = jev_scorer

    def audit_pr(
        self,
        *,
        pr_id: str,
        files: Sequence[str] | None = None,
        diff_text: str | None = None,
        head_sha: str = "",
        base: str = "origin/main",
        diff_ref: str | None = None,
        dry_run: bool = False,
        force: bool = False,
        use_jev: bool | str = "auto",
        audit_threshold: float = 0.35,
    ) -> AuditReceipt:
        """Run a risk-gated, 1-pass-capped, witness-verified Astra peer audit."""
        resolved_pr = str(pr_id).strip() or "#0"

        if files is None:
            collected_files, collected_diff, collected_sha = collect_git_diff(
                self.repo_root, base=base, diff_ref=diff_ref
            )
            files = collected_files
            if diff_text is None:
                diff_text = collected_diff
            if not head_sha:
                head_sha = collected_sha
        elif diff_text is None:
            diff_text = ""

        assessment = classify_diff_risk(
            files,
            diff_text,
            repo_root=self.repo_root,
            use_jev=use_jev,
            jev_scorer=self._jev_scorer,
            audit_threshold=audit_threshold,
        )
        policy = resolve_risk_tier_policy(assessment)

        # 1. Strict 1-pass-per-PR cap (checked before invoking Codex)
        existing = self.ledger.get_entry(resolved_pr)
        if not force and existing and int(existing.get("pass_count", 0)) >= 1:
            return AuditReceipt(
                pr_id=resolved_pr,
                head_sha=head_sha,
                diff_risk=assessment,
                pass_count=int(existing["pass_count"]),
                status="skipped_one_pass_cap",
                model=self.model,
                dry_run=dry_run,
                risk_policy=policy,
                witness_verdict=aggregate_witness_verdict(
                    WitnessVerificationResult(), risk_band=assessment.band
                ),
            )

        # 2. Semantic diff-risk gate (zero wasted calls on doc-only/low-risk diffs)
        if not assessment.should_audit:
            return AuditReceipt(
                pr_id=resolved_pr,
                head_sha=head_sha,
                diff_risk=assessment,
                pass_count=0,
                status="skipped_low_risk",
                model=self.model,
                dry_run=dry_run,
                risk_policy=policy,
                witness_verdict=aggregate_witness_verdict(
                    WitnessVerificationResult(), risk_band=assessment.band
                ),
            )

        # 3. Dry-run mode (never invokes Codex or mutates ledger)
        if dry_run:
            return AuditReceipt(
                pr_id=resolved_pr,
                head_sha=head_sha,
                diff_risk=assessment,
                pass_count=0,
                status="audited",
                model=self.model,
                dry_run=True,
                risk_policy=policy,
                witness_verdict=aggregate_witness_verdict(
                    WitnessVerificationResult(), risk_band=assessment.band
                ),
            )

        # 4. Graceful degradation when codex CLI is unavailable
        codex_exe = self._codex_discover()
        if codex_exe is None:
            degraded_reason = "codex CLI executable not found on PATH or local install"
            verdict = aggregate_witness_verdict(
                WitnessVerificationResult(),
                risk_band=assessment.band,
                degraded_reason=degraded_reason,
            )
            return AuditReceipt(
                pr_id=resolved_pr,
                head_sha=head_sha,
                diff_risk=assessment,
                pass_count=0,
                status="degraded_codex_unavailable",
                model=self.model,
                degraded_reason=degraded_reason,
                risk_policy=policy,
                witness_verdict=verdict,
            )

        # 5. Execute scoped cross-harness audit and auto-verify witness scars
        prompt = (
            f"Audit PR {resolved_pr} (risk={assessment.band}, score={assessment.score:.2f}). "
            f"High-risk paths: {', '.join(assessment.high_risk_paths or assessment.changed_files)}. "
            "Report P0/P1 findings with exact file:line citations and a reproducible verification command."
        )
        runner_kwargs: dict[str, Any] = {
            "codex_exe": codex_exe,
            "repo_root": self.repo_root,
            "model": self.model,
            "prompt": prompt,
        }
        try:
            sig = inspect.signature(self._codex_runner)
            if "effort" in sig.parameters or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                runner_kwargs["effort"] = policy.effort
        except (TypeError, ValueError):
            pass
        raw_findings = list(self._codex_runner(**runner_kwargs))
        verification = verify_astra_findings(raw_findings, repo_root=self.repo_root)
        verdict = aggregate_witness_verdict(verification, risk_band=assessment.band)

        provisional = AuditReceipt(
            pr_id=resolved_pr,
            head_sha=head_sha,
            diff_risk=assessment,
            pass_count=1,
            status="audited",
            model=self.model,
            verified_scars=verification.verified_scars,
            unverified_findings=verification.unverified_findings,
            risk_policy=policy,
            witness_verdict=verdict,
        )
        recorded_pass = self.ledger.record_pass(provisional)
        return AuditReceipt(
            pr_id=provisional.pr_id,
            head_sha=provisional.head_sha,
            diff_risk=provisional.diff_risk,
            pass_count=recorded_pass,
            status=provisional.status,
            model=provisional.model,
            verified_scars=provisional.verified_scars,
            unverified_findings=provisional.unverified_findings,
            risk_policy=policy,
            witness_verdict=verdict,
            timestamp_utc=provisional.timestamp_utc,
        )

    def audit_batch(
        self,
        requests: Sequence[Mapping[str, Any]],
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> list[AuditReceipt]:
        """Schedule parallel cross-harness audits with ZERO invented concurrency caps."""
        if not requests:
            return []
        worker_count = len(requests)
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    self.audit_pr,
                    pr_id=str(req.get("pr_id") or f"#{idx}"),
                    files=req.get("files"),
                    diff_text=req.get("diff_text"),
                    head_sha=str(req.get("head_sha") or ""),
                    base=str(req.get("base") or "origin/main"),
                    diff_ref=req.get("diff_ref"),
                    dry_run=dry_run,
                    force=force,
                    use_jev=req.get("use_jev", "auto"),
                )
                for idx, req in enumerate(requests)
            ]
            return [fut.result() for fut in futures]

    def status(self) -> dict[str, Any]:
        codex_exe = self._codex_discover()
        return {
            "ok": True,
            "pool_version": "v2",
            "model": self.model,
            "codex_available": codex_exe is not None,
            "codex_exe": str(codex_exe) if codex_exe else None,
            **self.ledger.summary(),
        }


def run_peer_sniper_audit(
    repo_root: str | Path,
    *,
    pr_id: str = "#0",
    base: str = "origin/main",
    diff_ref: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    ledger_path: str | Path | None = None,
) -> AuditReceipt:
    """Convenience entrypoint for single-PR Cross-Harness Astra Peer Sniper Pool v2 audit."""
    pool = AstraPoolV2(repo_root, ledger_path=ledger_path)
    return pool.audit_pr(
        pr_id=pr_id,
        base=base,
        diff_ref=diff_ref,
        dry_run=dry_run,
        force=force,
    )
