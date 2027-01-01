"""Monotonic version and epoch-replay downgrade rejection verifier for Fractalpus upgrades.

Pure Python 3.10+ stdlib module that builds on :mod:`fractalpus.upgrade_cells.monotonic_guard`
to enforce strict SemVer 2.0.0 ordering (including pre-release skew detection), strictly
non-negative integer epoch validation, epoch-replay rejection, optional commit-ancestry
verification, and deterministic SHA-384 verification receipts.

Zero third-party dependencies, zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.monotonic_guard import (
    evaluate_monotonic_guard,
    evaluate_version_progression,
    is_strict_ancestor,
    parse_semver_tuple,
)

# Strict SemVer 2.0.0 regex (optional leading v/V).
# Rejects trailing junk, empty identifiers, leading zeroes in numeric core components.
_STRICT_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


@dataclass(frozen=True)
class ParsedSemver:
    """Structured representation of a strict semantic version string."""

    raw: str
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @property
    def core_tuple(self) -> tuple[int, int, int]:
        """Return ``(major, minor, patch)`` core version tuple."""
        return (self.major, self.minor, self.patch)

    @property
    def is_prerelease(self) -> bool:
        """Return True iff this version carries pre-release identifiers."""
        return bool(self.prerelease)


def _split_prerelease_identifiers(prerelease_raw: str | None) -> tuple[str, ...]:
    if not prerelease_raw:
        return ()
    parts = prerelease_raw.split(".")
    # Reject empty identifiers or numeric identifiers with leading zeros (e.g. "01").
    for part in parts:
        if not part:
            return ()
        if part.isdigit() and len(part) > 1 and part.startswith("0"):
            raise ValueError(f"Invalid pre-release numeric identifier with leading zero: {part!r}")
    return tuple(parts)


def parse_strict_semver(version: str) -> ParsedSemver | None:
    """Parse a strict SemVer 2.0.0 string including pre-release and build metadata.

    Also cross-checks the core tuple against :func:`monotonic_guard.parse_semver_tuple`.
    Returns ``None`` if *version* is empty, malformed, or not strict SemVer.
    """
    if not isinstance(version, str):
        return None
    raw = version.strip()
    if not raw:
        return None
    match = _STRICT_SEMVER_RE.match(raw)
    if not match:
        return None

    core_from_guard = parse_semver_tuple(raw)
    if core_from_guard is None:
        return None

    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if (major, minor, patch) != core_from_guard:
        return None

    try:
        prerelease = _split_prerelease_identifiers(match.group(4))
    except ValueError:
        return None

    return ParsedSemver(
        raw=raw,
        major=major,
        minor=minor,
        patch=patch,
        prerelease=prerelease,
        build=match.group(5) or "",
    )


def _compare_prerelease_id(left: str, right: str) -> int:
    if left == right:
        return 0
    left_num = left.isdigit()
    right_num = right.isdigit()
    if left_num and right_num:
        li, ri = int(left), int(right)
        return -1 if li < ri else (1 if li > ri else 0)
    if left_num and not right_num:
        return -1
    if not left_num and right_num:
        return 1
    return -1 if left < right else 1


def compare_strict_semver(left: ParsedSemver, right: ParsedSemver) -> int:
    """Compare two :class:`ParsedSemver` values using SemVer 2.0.0 precedence.

    Returns ``-1`` if ``left < right``, ``0`` if equal precedence, ``1`` if ``left > right``.
    Build metadata is ignored per SemVer 2.0.0.
    """
    if left.core_tuple != right.core_tuple:
        return -1 if left.core_tuple < right.core_tuple else 1

    # A normal release has higher precedence than a pre-release with the same core tuple.
    if not left.prerelease and not right.prerelease:
        return 0
    if not left.prerelease and right.prerelease:
        return 1
    if left.prerelease and not right.prerelease:
        return -1

    for l_id, r_id in zip(left.prerelease, right.prerelease):
        cmp = _compare_prerelease_id(l_id, r_id)
        if cmp != 0:
            return cmp

    if len(left.prerelease) == len(right.prerelease):
        return 0
    return -1 if len(left.prerelease) < len(right.prerelease) else 1


def validate_epoch(epoch: Any) -> tuple[bool, int | None, str]:
    """Validate that *epoch* is a strictly non-negative ``int`` (excluding ``bool``)."""
    if epoch is None:
        return False, None, "Epoch must not be None."
    if isinstance(epoch, bool):
        return False, None, f"Epoch must be a non-negative int, not bool ({epoch!r})."
    if not isinstance(epoch, int):
        return False, None, f"Epoch must be a non-negative int, got {type(epoch).__name__}."
    if epoch < 0:
        return False, None, f"Epoch must be non-negative, got {epoch}."
    return True, epoch, ""


def compute_receipt_sha384(payload: dict[str, Any]) -> str:
    """Compute a deterministic 96-character lowercase SHA-384 hex digest of *payload*."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


@dataclass(frozen=True)
class VersionEpochVerificationResult:
    """Result and deterministic SHA-384 proof of a version + epoch transition check."""

    allow: bool
    decision: str
    is_downgrade: bool
    is_prerelease_skew: bool
    is_epoch_replay: bool
    current_version: str
    target_version: str
    current_epoch: int | None
    target_epoch: int | None
    exact_tag: bool
    reason: str
    guard_version_decision: str
    receipt_sha384: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a plain JSON-compatible dictionary."""
        return {
            "allow": self.allow,
            "decision": self.decision,
            "is_downgrade": self.is_downgrade,
            "is_prerelease_skew": self.is_prerelease_skew,
            "is_epoch_replay": self.is_epoch_replay,
            "current_version": self.current_version,
            "target_version": self.target_version,
            "current_epoch": self.current_epoch,
            "target_epoch": self.target_epoch,
            "exact_tag": self.exact_tag,
            "reason": self.reason,
            "guard_version_decision": self.guard_version_decision,
            "receipt_sha384": self.receipt_sha384,
            "verified_at_utc": self.verified_at_utc,
        }


def verify_version_epoch_transition(
    current_version: str,
    target_version: str,
    *,
    current_epoch: Any,
    target_epoch: Any,
    exact_tag: bool = False,
) -> VersionEpochVerificationResult:
    """Verify monotonic SemVer 2.0.0 progression and non-decreasing epoch transition.

    Decisions:
    - ``allow_upgrade``: strict forward semver upgrade with ``target_epoch >= current_epoch``.
    - ``no_op_same_version``: equal semver precedence and equal epoch.
    - ``idempotent_epoch_advance``: equal semver precedence and strictly newer epoch.
    - ``exact_tag_override``: downgrade / pre-release skew / epoch replay explicitly allowed
      via ``exact_tag=True``.
    - ``reject_downgrade``: major, minor, patch, or pre-release regression.
    - ``reject_prerelease_skew``: same core tuple where target is an older pre-release or
      a pre-release attempting to overwrite an already-released version.
    - ``reject_epoch_replay``: ``target_epoch < current_epoch``.
    - ``reject_invalid_epoch``: non-int, bool, float, str, None, or negative epoch (always fail-closed).
    - ``block_unparseable_version``: empty, malformed, or non-strict semver string.
    """
    if not isinstance(exact_tag, bool):
        raise TypeError(f"exact_tag must be a bool, got {type(exact_tag).__name__}")

    cur_ver_raw = str(current_version or "").strip() if isinstance(current_version, str) else ""
    tgt_ver_raw = str(target_version or "").strip() if isinstance(target_version, str) else ""

    guard_eval = evaluate_version_progression(
        cur_ver_raw,
        tgt_ver_raw,
        exact_tag=exact_tag,
    )
    guard_version_decision = str(guard_eval.get("decision", ""))

    cur_epoch_ok, cur_epoch_val, cur_epoch_err = validate_epoch(current_epoch)
    tgt_epoch_ok, tgt_epoch_val, tgt_epoch_err = validate_epoch(target_epoch)

    is_downgrade = False
    is_prerelease_skew = False
    is_epoch_replay = False

    if not cur_epoch_ok or not tgt_epoch_ok:
        allow = False
        decision = "reject_invalid_epoch"
        err_parts = [msg for msg in (cur_epoch_err, tgt_epoch_err) if msg]
        reason = "Invalid epoch (fail-closed): " + " ".join(err_parts)
    else:
        assert cur_epoch_val is not None and tgt_epoch_val is not None
        cur_parsed = parse_strict_semver(current_version)
        tgt_parsed = parse_strict_semver(target_version)

        if cur_parsed is None or tgt_parsed is None:
            allow = False
            decision = "block_unparseable_version"
            if exact_tag:
                allow = True
                decision = "exact_tag_override"
                reason = (
                    "Unparseable semantic version; allowed via --exact-tag override."
                )
            else:
                reason = (
                    f"Malformed or unparseable strict semantic version "
                    f"(current={cur_ver_raw!r}, target={tgt_ver_raw!r}); refusing upgrade."
                )
        elif tgt_epoch_val < cur_epoch_val:
            is_epoch_replay = True
            if exact_tag:
                allow = True
                decision = "exact_tag_override"
                reason = (
                    f"Epoch replay {cur_epoch_val} -> {tgt_epoch_val} allowed via "
                    "--exact-tag override."
                )
            else:
                allow = False
                decision = "reject_epoch_replay"
                reason = (
                    f"Epoch replay rejected: target epoch {tgt_epoch_val} < "
                    f"current epoch {cur_epoch_val}."
                )
        else:
            cmp = compare_strict_semver(tgt_parsed, cur_parsed)
            if cmp < 0:
                is_downgrade = True
                if tgt_parsed.core_tuple == cur_parsed.core_tuple:
                    is_prerelease_skew = True
                if exact_tag:
                    allow = True
                    decision = "exact_tag_override"
                    reason = (
                        f"Downgrade {cur_parsed.raw} -> {tgt_parsed.raw} allowed via "
                        "--exact-tag override."
                    )
                else:
                    allow = False
                    decision = (
                        "reject_prerelease_skew"
                        if is_prerelease_skew
                        else "reject_downgrade"
                    )
                    reason = (
                        f"Pre-release skew downgrade rejected: {tgt_parsed.raw} < {cur_parsed.raw}."
                        if is_prerelease_skew
                        else f"Silent downgrade rejected: {tgt_parsed.raw} < {cur_parsed.raw}."
                    )
            elif cmp == 0:
                allow = True
                if tgt_epoch_val > cur_epoch_val:
                    decision = "idempotent_epoch_advance"
                    reason = (
                        f"Equal version {tgt_parsed.raw} with advancing epoch "
                        f"{cur_epoch_val} -> {tgt_epoch_val}."
                    )
                else:
                    decision = "no_op_same_version"
                    reason = (
                        f"Target version {tgt_parsed.raw} and epoch {tgt_epoch_val} "
                        "match current state."
                    )
            else:
                allow = True
                decision = "allow_upgrade"
                reason = (
                    f"Monotonic upgrade allowed: {cur_parsed.raw} (epoch {cur_epoch_val}) -> "
                    f"{tgt_parsed.raw} (epoch {tgt_epoch_val})."
                )

    proof_payload: dict[str, Any] = {
        "allow": allow,
        "current_epoch": cur_epoch_val,
        "current_version": cur_ver_raw,
        "decision": decision,
        "exact_tag": exact_tag,
        "guard_version_decision": guard_version_decision,
        "is_downgrade": is_downgrade,
        "is_epoch_replay": is_epoch_replay,
        "is_prerelease_skew": is_prerelease_skew,
        "reason": reason,
        "schema_version": "hd3.monotonic_version_epoch.v1",
        "target_epoch": tgt_epoch_val,
        "target_version": tgt_ver_raw,
    }
    receipt_sha384 = compute_receipt_sha384(proof_payload)
    verified_at_utc = datetime.now(timezone.utc).isoformat()

    return VersionEpochVerificationResult(
        allow=allow,
        decision=decision,
        is_downgrade=is_downgrade,
        is_prerelease_skew=is_prerelease_skew,
        is_epoch_replay=is_epoch_replay,
        current_version=cur_ver_raw,
        target_version=tgt_ver_raw,
        current_epoch=cur_epoch_val,
        target_epoch=tgt_epoch_val,
        exact_tag=exact_tag,
        reason=reason,
        guard_version_decision=guard_version_decision,
        receipt_sha384=receipt_sha384,
        verified_at_utc=verified_at_utc,
    )


@dataclass(frozen=True)
class UpgradeMonotonicityReceipt:
    """Combined version/epoch + optional commit-ancestry verification receipt."""

    allow: bool
    decision: str
    version_epoch: VersionEpochVerificationResult
    commit_guard: dict[str, Any] | None
    strict_ancestor_downgrade: bool
    receipt_sha384: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this combined receipt to a plain JSON-compatible dictionary."""
        return {
            "allow": self.allow,
            "decision": self.decision,
            "version_epoch": self.version_epoch.to_dict(),
            "commit_guard": self.commit_guard,
            "strict_ancestor_downgrade": self.strict_ancestor_downgrade,
            "receipt_sha384": self.receipt_sha384,
            "verified_at_utc": self.verified_at_utc,
        }


def verify_upgrade_monotonicity(
    current_version: str,
    target_version: str,
    *,
    current_epoch: Any,
    target_epoch: Any,
    exact_tag: bool = False,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    target_commit_sha: str = "",
    target_ref: str = "",
    git_runner: Callable[..., Any] | None = None,
) -> UpgradeMonotonicityReceipt:
    """Verify full upgrade monotonicity across version, epoch, and optional commit ancestry."""
    ve_result = verify_version_epoch_transition(
        current_version,
        target_version,
        current_epoch=current_epoch,
        target_epoch=target_epoch,
        exact_tag=exact_tag,
    )

    commit_guard: dict[str, Any] | None = None
    strict_ancestor_downgrade = False

    if repo_root is not None and plugins_dir is not None:
        commit_guard = evaluate_monotonic_guard(
            repo_root=Path(repo_root),
            plugins_dir=Path(plugins_dir),
            target_commit_sha=target_commit_sha,
            target_ref=target_ref,
            exact_tag=exact_tag,
            git_runner=git_runner,
        )
        strict_ancestor_downgrade = bool(commit_guard.get("is_strict_ancestor_downgrade"))
        activated_sha = str(commit_guard.get("activated_commit_sha") or "").strip()
        resolved_target_sha = str(commit_guard.get("target_commit_sha") or "").strip()
        if activated_sha and resolved_target_sha and not strict_ancestor_downgrade:
            strict_ancestor_downgrade = is_strict_ancestor(
                Path(repo_root),
                resolved_target_sha,
                activated_sha,
                git_runner=git_runner,
            )

    if not ve_result.allow:
        allow = False
        decision = ve_result.decision
    elif commit_guard is not None and not bool(commit_guard.get("allow_github_overwrite")):
        allow = False
        decision = str(commit_guard.get("recommended_action") or "block_unverified")
    else:
        allow = True
        decision = ve_result.decision

    proof_payload: dict[str, Any] = {
        "allow": allow,
        "commit_guard": commit_guard,
        "decision": decision,
        "schema_version": "hd3.upgrade_monotonicity.v1",
        "strict_ancestor_downgrade": strict_ancestor_downgrade,
        "version_epoch_receipt_sha384": ve_result.receipt_sha384,
    }
    receipt_sha384 = compute_receipt_sha384(proof_payload)
    verified_at_utc = datetime.now(timezone.utc).isoformat()

    return UpgradeMonotonicityReceipt(
        allow=allow,
        decision=decision,
        version_epoch=ve_result,
        commit_guard=commit_guard,
        strict_ancestor_downgrade=strict_ancestor_downgrade,
        receipt_sha384=receipt_sha384,
        verified_at_utc=verified_at_utc,
    )
