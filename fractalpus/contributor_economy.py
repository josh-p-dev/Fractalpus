"""Contributor Economy: Tiered trust, strikes, appeals, issue claiming, and PR gate.

Implements Tier 0/1/2 contributor reputation and access control for Fractalpus
open-source co-swarming:
- TIER_0 (0, "untrusted"): restricted to safe globs ("docs/**", "tests/**") + explicit
  good-first-swarm issue globs; fail-closed on sensitive/infra paths.
- TIER_1 (1, "verified"): clean_merged_prs >= 2, reputation >= 0.70, active_strikes == 0.
- TIER_2 (2, "trusted"): clean_merged_prs >= 5, reputation >= 0.90, total_strikes == 0.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from fractalpus import oss_shield
from fractalpus.blackboard_g1 import ExecutionReceipt, PeerReputationLedger
from fractalpus.team_coswarm import (
    InMemoryLeaseStore,
    LeaseConflictError,
    LeaseRecord,
    LeaseStore,
    TeamCoswarmError,
    TeamSecurityError,
    acquire_lease,
    compute_team_branch,
    globs_overlap,
    parse_ttl_seconds,
    validate_github_handle,
)

if TYPE_CHECKING:
    from fractalpus.oss_shield import ForkTrustVerdict

TIER_0 = 0
TIER_1 = 1
TIER_2 = 2

TIER_NAMES: dict[int, str] = {
    TIER_0: "untrusted",
    TIER_1: "verified",
    TIER_2: "trusted",
}

TIER_0_DEFAULT_GLOBS: tuple[str, ...] = ("docs/**", "tests/**")

TIER_0_FORBIDDEN_GLOBS: tuple[str, ...] = (
    ".github/workflows/**",
    "hooks/**",
    "scripts/org_bus*",
    "pyproject.toml",
    "plugin.json",
    ".ops/**",
)


class ContributorEconomyError(Exception):
    """Base error for contributor economy operations."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp_reputation(value: float) -> float:
    return max(0.0, min(1.0, round(float(value), 6)))


def _is_active_strike(strike: StrikeRecord) -> bool:
    return strike.appeal_status not in ("overturned", "resolved", "dismissed")


def _is_forbidden_tier0_path(path_or_glob: str) -> bool:
    norm = path_or_glob.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return True
    for forbidden in TIER_0_FORBIDDEN_GLOBS:
        if globs_overlap(norm, forbidden):
            return True
    if oss_shield.classify_sensitive_paths([norm]):
        return True
    return False


@dataclass(frozen=True)
class StrikeRecord:
    """Immutable record of a contributor strike."""

    strike_id: str
    reason: str
    penalty: float
    timestamp: str
    pr_id: str | None = None
    appealable: bool = True
    appeal_status: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "strike_id": self.strike_id,
            "reason": self.reason,
            "penalty": float(self.penalty),
            "timestamp": self.timestamp,
            "pr_id": self.pr_id,
            "appealable": bool(self.appealable),
            "appeal_status": self.appeal_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StrikeRecord:
        return cls(
            strike_id=str(data["strike_id"]),
            reason=str(data["reason"]),
            penalty=float(data["penalty"]),
            timestamp=str(data["timestamp"]),
            pr_id=str(data["pr_id"]) if data.get("pr_id") is not None else None,
            appealable=bool(data.get("appealable", True)),
            appeal_status=str(data.get("appeal_status", "none")),
        )


@dataclass(frozen=True)
class ContributorProfile:
    """Immutable snapshot of a contributor's reputation, tier, strikes, and history."""

    handle: str
    tier: int
    reputation: float
    clean_merged_prs: int
    strikes: tuple[StrikeRecord, ...] = ()
    appeal_pending: bool = False
    history: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "tier": int(self.tier),
            "reputation": float(self.reputation),
            "clean_merged_prs": int(self.clean_merged_prs),
            "strikes": [s.to_dict() for s in self.strikes],
            "appeal_pending": bool(self.appeal_pending),
            "history": [dict(h) for h in self.history],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContributorProfile:
        return cls(
            handle=str(data["handle"]),
            tier=int(data.get("tier", TIER_0)),
            reputation=float(data.get("reputation", 0.5)),
            clean_merged_prs=int(data.get("clean_merged_prs", 0)),
            strikes=tuple(StrikeRecord.from_dict(s) for s in data.get("strikes", ())),
            appeal_pending=bool(data.get("appeal_pending", False)),
            history=tuple(dict(h) for h in data.get("history", ())),
        )


@dataclass(frozen=True)
class ClaimPlan:
    """Plan returned when a contributor claims an issue."""

    issue_id: int
    handle: str
    tier: int
    branch: str
    allowed_globs: tuple[str, ...]
    preflight_command: str
    lease: LeaseRecord

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": int(self.issue_id),
            "handle": self.handle,
            "tier": int(self.tier),
            "branch": self.branch,
            "allowed_globs": list(self.allowed_globs),
            "preflight_command": self.preflight_command,
            "lease": self.lease.to_dict(),
        }

    def keys(self) -> Any:
        return self.to_dict().keys()

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass(frozen=True)
class GateVerdict:
    """Verdict from evaluating a contributor PR against security, scope, and quality gates."""

    passed: bool
    tier: int
    handle: str
    shield_verdict: Any
    borax_findings: tuple[dict[str, Any], ...] = ()
    forbidden_paths: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    requires_maintainer_signoff: bool = False

    def to_dict(self) -> dict[str, Any]:
        shield_dict = (
            self.shield_verdict.to_dict()
            if hasattr(self.shield_verdict, "to_dict")
            else self.shield_verdict
        )
        return {
            "passed": bool(self.passed),
            "tier": int(self.tier),
            "handle": self.handle,
            "shield_verdict": shield_dict,
            "borax_findings": [dict(f) for f in self.borax_findings],
            "forbidden_paths": list(self.forbidden_paths),
            "reasons": list(self.reasons),
            "requires_maintainer_signoff": bool(self.requires_maintainer_signoff),
        }

    def keys(self) -> Any:
        return self.to_dict().keys()

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        tier_label = TIER_NAMES.get(self.tier, str(self.tier))
        lines = [
            f"## PR Gate Verdict: {status}",
            f"- **Contributor:** `{self.handle}` (Tier {self.tier} / {tier_label})",
            f"- **Maintainer Signoff Required:** {'Yes' if self.requires_maintainer_signoff else 'No'}",
        ]
        if self.forbidden_paths:
            lines.append(f"- **Forbidden Paths:** {', '.join(f'`{p}`' for p in self.forbidden_paths)}")
        if self.borax_findings:
            lines.append(f"- **Borax Findings:** {len(self.borax_findings)}")
        if self.reasons:
            lines.append("- **Reasons:**")
            for reason in self.reasons:
                lines.append(f"  - {reason}")
        return "\n".join(lines)


class ContributorLedger:
    """Persistent ledger tracking contributor profiles, tiers, strikes, and appeals."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        peer_ledger: PeerReputationLedger | None = None,
        profiles: dict[str, ContributorProfile] | None = None,
    ) -> None:
        self.path: Path | None = Path(path) if path is not None else None
        self.peer_ledger = peer_ledger
        self._profiles: dict[str, ContributorProfile] = dict(profiles or {})

    def _normalize_handle(self, handle: str) -> str:
        return validate_github_handle(handle).lower()

    def get_profile(self, handle: str) -> ContributorProfile:
        valid_handle = validate_github_handle(handle)
        key = valid_handle.lower()
        if key not in self._profiles:
            profile = ContributorProfile(
                handle=valid_handle,
                tier=TIER_0,
                reputation=0.5,
                clean_merged_prs=0,
                strikes=(),
                appeal_pending=False,
                history=(),
            )
            self._profiles[key] = profile
        return self._profiles[key]

    def compute_tier(self, profile_or_handle: ContributorProfile | str) -> int:
        profile = (
            self.get_profile(profile_or_handle)
            if isinstance(profile_or_handle, str)
            else profile_or_handle
        )
        total_strikes = len(profile.strikes)
        active_strikes = sum(1 for s in profile.strikes if _is_active_strike(s))
        if (
            profile.clean_merged_prs >= 5
            and profile.reputation >= 0.90
            and total_strikes == 0
        ):
            return TIER_2
        if (
            profile.clean_merged_prs >= 2
            and profile.reputation >= 0.70
            and active_strikes == 0
        ):
            return TIER_1
        return TIER_0

    def _sync_peer_ledger(self, handle: str, event_type: str, **details: Any) -> None:
        if self.peer_ledger is not None and hasattr(self.peer_ledger, "record_civic_event"):
            self.peer_ledger.record_civic_event(handle, event_type, **details)

    def record_clean_merge(
        self,
        handle: str,
        *,
        pr_id: str | None = None,
        issue_number: int | None = None,
        reputation_delta: float = 0.15,
    ) -> ContributorProfile:
        profile = self.get_profile(handle)
        new_rep = _clamp_reputation(profile.reputation + float(reputation_delta))
        new_prs = profile.clean_merged_prs + 1
        event = {
            "event": "clean_merge",
            "timestamp": _utc_now_iso(),
            "pr_id": pr_id,
            "issue_number": issue_number,
            "reputation_delta": float(reputation_delta),
        }
        updated = dataclasses.replace(
            profile,
            reputation=new_rep,
            clean_merged_prs=new_prs,
            history=profile.history + (event,),
        )
        updated = dataclasses.replace(updated, tier=self.compute_tier(updated))
        self._profiles[self._normalize_handle(handle)] = updated
        self._sync_peer_ledger(
            profile.handle,
            "clean_merge",
            pr_id=pr_id,
            issue_number=issue_number,
            reputation_delta=reputation_delta,
        )
        return updated

    def record_strike(
        self,
        handle: str,
        *,
        reason: str,
        penalty: float = 0.35,
        pr_id: str | None = None,
        appealable: bool = True,
        strike_id: str | None = None,
    ) -> ContributorProfile:
        profile = self.get_profile(handle)
        ts = _utc_now_iso()
        sid = strike_id or f"strike-{len(profile.strikes) + 1}-{hashlib.sha256(f'{profile.handle}:{reason}:{ts}'.encode('utf-8')).hexdigest()[:8]}"
        strike = StrikeRecord(
            strike_id=sid,
            reason=reason,
            penalty=float(penalty),
            timestamp=ts,
            pr_id=pr_id,
            appealable=bool(appealable),
            appeal_status="none",
        )
        new_rep = _clamp_reputation(profile.reputation - float(penalty))
        event = {
            "event": "strike",
            "timestamp": ts,
            "strike_id": sid,
            "reason": reason,
            "penalty": float(penalty),
            "pr_id": pr_id,
        }
        updated = dataclasses.replace(
            profile,
            reputation=new_rep,
            strikes=profile.strikes + (strike,),
            history=profile.history + (event,),
        )
        updated = dataclasses.replace(updated, tier=self.compute_tier(updated))
        self._profiles[self._normalize_handle(handle)] = updated
        self._sync_peer_ledger(
            profile.handle,
            "strike",
            strike_id=sid,
            reason=reason,
            penalty=penalty,
            pr_id=pr_id,
        )
        return updated

    def submit_appeal(
        self,
        handle: str,
        *,
        strike_id: str,
        justification: str = "",
    ) -> ContributorProfile:
        profile = self.get_profile(handle)
        found = False
        new_strikes: list[StrikeRecord] = []
        for strike in profile.strikes:
            if strike.strike_id == strike_id:
                if not strike.appealable:
                    raise ContributorEconomyError(f"Strike '{strike_id}' is not appealable")
                found = True
                new_strikes.append(dataclasses.replace(strike, appeal_status="pending"))
            else:
                new_strikes.append(strike)
        if not found:
            raise ContributorEconomyError(
                f"Strike '{strike_id}' not found for contributor '{profile.handle}'"
            )
        event = {
            "event": "appeal_submitted",
            "timestamp": _utc_now_iso(),
            "strike_id": strike_id,
            "justification": justification,
        }
        updated = dataclasses.replace(
            profile,
            strikes=tuple(new_strikes),
            appeal_pending=True,
            history=profile.history + (event,),
        )
        self._profiles[self._normalize_handle(handle)] = updated
        self._sync_peer_ledger(
            profile.handle,
            "appeal_submitted",
            strike_id=strike_id,
            justification=justification,
        )
        return updated

    def save(self, path: Path | str | None = None) -> Path:
        target = Path(path) if path is not None else self.path
        if target is None:
            raise ContributorEconomyError("No path specified for ContributorLedger.save()")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "profiles": {k: v.to_dict() for k, v in sorted(self._profiles.items())},
        }
        target.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        self.path = target
        return target

    @classmethod
    def load(
        cls,
        path: Path | str,
        *,
        peer_ledger: PeerReputationLedger | None = None,
    ) -> ContributorLedger:
        target = Path(path)
        if not target.exists():
            return cls(path=target, peer_ledger=peer_ledger)
        raw = json.loads(target.read_text(encoding="utf-8"))
        profiles_raw = raw.get("profiles", {})
        profiles = {
            k.lower(): ContributorProfile.from_dict(v)
            for k, v in profiles_raw.items()
        }
        return cls(path=target, peer_ledger=peer_ledger, profiles=profiles)


def claim_issue(
    issue_id: int | str,
    *,
    handle: str,
    allowed_globs: Sequence[str] | None = None,
    ttl_seconds: int = 3600,
    ttl: int | str | None = None,
    ledger: ContributorLedger | None = None,
    ledger_path: Path | str | None = None,
    lease_store: LeaseStore | None = None,
) -> ClaimPlan:
    """Claim an issue for a contributor, enforcing tier glob restrictions and lease acquisition."""
    issue_num = int(issue_id)
    valid_handle = validate_github_handle(handle)
    if ledger is not None:
        active_ledger = ledger
    elif ledger_path is not None:
        active_ledger = ContributorLedger.load(ledger_path)
    else:
        active_ledger = ContributorLedger()
    profile = active_ledger.get_profile(valid_handle)
    tier = active_ledger.compute_tier(profile)

    requested_globs = tuple(allowed_globs) if allowed_globs is not None else TIER_0_DEFAULT_GLOBS
    if not requested_globs:
        raise ContributorEconomyError("At least one allowed glob pattern is required")

    if tier == TIER_0:
        forbidden = [g for g in requested_globs if _is_forbidden_tier0_path(g)]
        if forbidden:
            raise ContributorEconomyError(
                f"Tier 0 contributor '{valid_handle}' cannot claim forbidden paths: {forbidden}"
            )

    eff_ttl = parse_ttl_seconds(ttl) if ttl is not None else ttl_seconds
    store = lease_store if lease_store is not None else InMemoryLeaseStore()
    lease = acquire_lease(
        store,
        issue=issue_num,
        holder=valid_handle,
        globs=requested_globs,
        ttl_seconds=eff_ttl,
    )
    branch = compute_team_branch(f"issue-{issue_num}", handle=valid_handle)
    preflight_command = f"pytest -q && python -m fractalpus.contributor_economy --verify-issue {issue_num}"
    if ledger_path is not None:
        active_ledger.save(ledger_path)
    return ClaimPlan(
        issue_id=issue_num,
        handle=valid_handle,
        tier=tier,
        branch=branch,
        allowed_globs=lease.globs,
        preflight_command=preflight_command,
        lease=lease,
    )


def _run_borax_audit(
    diff_files: Sequence[str],
    repo_root: Path | None,
) -> tuple[dict[str, Any], ...]:
    root = repo_root if repo_root is not None else Path.cwd()
    script_path = root / "scripts" / "borax_stub_audit.py"
    if not script_path.exists():
        return ()
    spec = importlib.util.spec_from_file_location("borax_stub_audit", script_path)
    if spec is None or spec.loader is None:
        return ()
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("borax_stub_audit", module)
    spec.loader.exec_module(module)

    findings: list[dict[str, Any]] = []
    run_fn = getattr(module, "run_borax_stub_audit", None)
    if callable(run_fn):
        report = run_fn(root)
        alarms = getattr(report, "alarms", ())
        diff_set = {p.replace("\\", "/").lstrip("./") for p in diff_files}
        for alarm in alarms:
            alarm_dict = alarm.to_dict() if hasattr(alarm, "to_dict") else {"alarm": str(alarm)}
            alarm_path = str(alarm_dict.get("file", alarm_dict.get("path", ""))).replace("\\", "/").lstrip("./")
            if not diff_set or not alarm_path or alarm_path in diff_set:
                findings.append(alarm_dict)
    return tuple(findings)


def evaluate_pr_gate(
    diff_files: Sequence[str],
    *,
    handle: str,
    diff_text: str = "",
    test_receipt: ExecutionReceipt | None = None,
    ledger: ContributorLedger | None = None,
    run_borax: bool = True,
    repo_root: Path | None = None,
) -> GateVerdict:
    """Evaluate a contributor PR against OSS shield, tier path restrictions, Borax audit, and receipts."""
    valid_handle = validate_github_handle(handle)
    active_ledger = ledger if ledger is not None else ContributorLedger()
    profile = active_ledger.get_profile(valid_handle)
    tier = active_ledger.compute_tier(profile)

    reasons: list[str] = []
    forbidden_paths: list[str] = []

    if tier == TIER_0:
        for path in diff_files:
            if _is_forbidden_tier0_path(path):
                forbidden_paths.append(path)
        if forbidden_paths:
            reasons.append(
                f"Tier 0 contributor '{valid_handle}' modified forbidden paths: {', '.join(forbidden_paths)}"
            )

    scan_fn = getattr(oss_shield, "scan_fork_contribution", None)
    if callable(scan_fn):
        shield_verdict = scan_fn(
            diff_files,
            diff_text=diff_text,
            contributor_tier=tier,
            contributor_reputation=profile.reputation,
            is_fork=True,
            repo_root=repo_root,
        )
        if hasattr(shield_verdict, "passed") and not shield_verdict.passed:
            reasons.append("OSS shield scan failed")
    else:
        sensitive = oss_shield.classify_sensitive_paths(diff_files)
        shield_verdict = {"passed": not bool(sensitive), "sensitive_paths": list(sensitive)}
        if sensitive:
            reasons.append(f"Sensitive paths detected: {', '.join(sensitive)}")

    borax_findings: tuple[dict[str, Any], ...] = ()
    if run_borax:
        borax_findings = _run_borax_audit(diff_files, repo_root)
        if borax_findings:
            reasons.append(f"Borax stub audit reported {len(borax_findings)} finding(s)")

    if test_receipt is not None:
        if isinstance(test_receipt.exit_code, bool) or not isinstance(test_receipt.exit_code, int):
            reasons.append("Invalid test_receipt exit_code")
        elif test_receipt.exit_code != 0:
            reasons.append(f"Test receipt failed with exit_code={test_receipt.exit_code}")

    requires_signoff = tier == TIER_0 or bool(forbidden_paths)
    passed = len(reasons) == 0

    return GateVerdict(
        passed=passed,
        tier=tier,
        handle=valid_handle,
        shield_verdict=shield_verdict,
        borax_findings=borax_findings,
        forbidden_paths=tuple(forbidden_paths),
        reasons=tuple(reasons),
        requires_maintainer_signoff=requires_signoff,
    )


def verify_pr_submission(
    diff_files: Sequence[str],
    *,
    handle: str,
    diff_text: str = "",
    test_receipt: ExecutionReceipt | None = None,
    ledger: ContributorLedger | None = None,
    run_borax: bool = True,
    repo_root: Path | None = None,
) -> GateVerdict:
    """Alias/wrapper for evaluate_pr_gate to verify a contributor PR submission."""
    return evaluate_pr_gate(
        diff_files,
        handle=handle,
        diff_text=diff_text,
        test_receipt=test_receipt,
        ledger=ledger,
        run_borax=run_borax,
        repo_root=repo_root,
    )


def _load_cli_ledger(ledger_path: Path | str | None) -> ContributorLedger:
    return ContributorLedger.load(ledger_path) if ledger_path is not None else ContributorLedger()


def _read_diff_text(diff_file: Path | str | None) -> str:
    if diff_file is None:
        return ""
    return Path(diff_file).read_text(encoding="utf-8")


def get_status(
    *,
    issue_id: int | str | None = None,
    handle: str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Return contributor status and optional issue context for CLI."""
    active_ledger = _load_cli_ledger(ledger_path)
    result: dict[str, Any] = {"ok": True}
    if issue_id is not None:
        result["issue_id"] = int(issue_id)
    if handle is not None:
        valid_handle = validate_github_handle(handle)
        profile = active_ledger.get_profile(valid_handle)
        result["handle"] = valid_handle
        result["tier"] = active_ledger.compute_tier(profile)
        result["profile"] = profile.to_dict()
    return result


def verify_pr(
    *,
    diff_files: Sequence[str] | None = None,
    handle: str | None = None,
    diff_file: Path | str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """CLI helper wrapping verify_pr_submission."""
    if not handle:
        raise ContributorEconomyError("handle is required")
    active_ledger = _load_cli_ledger(ledger_path)
    verdict = verify_pr_submission(
        tuple(diff_files or ()),
        handle=handle,
        diff_text=_read_diff_text(diff_file),
        ledger=active_ledger,
    )
    return {"ok": verdict.passed, **verdict.to_dict()}


def get_reputation(
    *,
    handle: str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """CLI helper returning contributor reputation and profile."""
    if not handle:
        raise ContributorEconomyError("handle is required")
    active_ledger = _load_cli_ledger(ledger_path)
    valid_handle = validate_github_handle(handle)
    profile = active_ledger.get_profile(valid_handle)
    return {"handle": valid_handle, "score": profile.reputation, **profile.to_dict()}


def run_gate(
    *,
    diff_files: Sequence[str] | None = None,
    handle: str | None = None,
    diff_file: Path | str | None = None,
    ledger_path: Path | str | None = None,
    no_borax: bool = False,
) -> dict[str, Any]:
    """CLI helper wrapping evaluate_pr_gate."""
    if not handle:
        raise ContributorEconomyError("handle is required")
    active_ledger = _load_cli_ledger(ledger_path)
    verdict = evaluate_pr_gate(
        tuple(diff_files or ()),
        handle=handle,
        diff_text=_read_diff_text(diff_file),
        ledger=active_ledger,
        run_borax=not no_borax,
    )
    return {"ok": verdict.passed, **verdict.to_dict()}


__all__ = [
    "TIER_0",
    "TIER_1",
    "TIER_2",
    "TIER_NAMES",
    "TIER_0_DEFAULT_GLOBS",
    "TIER_0_FORBIDDEN_GLOBS",
    "ContributorEconomyError",
    "StrikeRecord",
    "ContributorProfile",
    "ClaimPlan",
    "GateVerdict",
    "ContributorLedger",
    "claim_issue",
    "evaluate_pr_gate",
    "verify_pr_submission",
    "get_status",
    "verify_pr",
    "get_reputation",
    "run_gate",
]
