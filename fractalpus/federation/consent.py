"""Unified fail-closed consent and airgap gate for Fractalpus federation."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from fractalpus.federation_consent.consent_store import (
    ConsentRecord,
    StandingConsentCheck,
    StandingConsentGrant,
    canonicalize_repo_ref,
    check_standing_consent,
    ensure_consent_git_exclude,
    grant_standing_consent,
    list_standing_consents,
    load_consent_record,
    record_consent_decision,
    revoke_standing_consent,
    standing_consent_status,
)
from fractalpus.federation_v2.hub import (
    check_airgap_mode,
    is_repo_opted_in,
    opt_in_federation,
)
from fractalpus.federation_v2.types import AirgapBlockedError, ConsentRequiredError


def grant_repo_consent(
    repo_path: str | Path,
    *,
    scope: str = "all_local_repos",
    allowed_peer_repos: Sequence[str | Path] = (),
    forbidden_identifiers: Iterable[str] = (),
    global_consent_path: str | Path | None = None,
    persist_global: bool = False,
) -> ConsentRecord:
    """Grant explicit federation opt-in consent in both consent_store and federation_v2."""
    record = record_consent_decision(
        repo_path,
        consent_state="granted",
        scope=scope,
        allowed_peer_repos=allowed_peer_repos,
        global_consent_path=global_consent_path,
        persist_global=persist_global,
    )
    opt_in_federation(
        repo_path,
        enabled=True,
        forbidden_identifiers=forbidden_identifiers,
    )
    return record


def revoke_repo_consent(
    repo_path: str | Path,
    *,
    global_consent_path: str | Path | None = None,
    persist_global: bool = False,
) -> ConsentRecord:
    """Revoke federation consent in both consent_store and federation_v2."""
    record = record_consent_decision(
        repo_path,
        consent_state="declined",
        global_consent_path=global_consent_path,
        persist_global=persist_global,
    )
    opt_in_federation(repo_path, enabled=False)
    return record


def check_repo_consent(
    repo_path: str | Path,
    *,
    operation: str,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
) -> tuple[bool, str]:
    """Evaluate fail-closed airgap and consent status for *operation*."""
    del operation  # Reserved for audit/policy extensions.
    blocked, airgap_source = check_airgap_mode(
        repo_path=repo_path,
        hub_dir=hub_dir,
        cli_airgap=airgap,
    )
    if blocked:
        return False, f"airgap_blocked:{airgap_source}"

    record = load_consent_record(
        repo_path,
        global_consent_path=global_consent_path,
    )
    if record.source == "airgap_override":
        return False, "airgap_blocked:repo_config"
    if record.consent_state == "declined" or record.source == "fail_closed_corrupt":
        return False, "consent_declined"

    if record.consent_state == "granted" and record.enabled:
        if record.scope == "selected_peer_repos" and peer_repo is not None:
            peer_canon = canonicalize_repo_ref(peer_repo)
            peer_name = Path(peer_repo).name.strip().replace("\\", "/").strip("/")
            if (
                peer_canon not in record.allowed_peer_repos
                and peer_name not in record.allowed_peer_repos
            ):
                return False, "peer_not_allowed"
        return True, "consent_granted"

    if is_repo_opted_in(repo_path):
        return True, "opted_in_v2"

    return False, "consent_unasked"


def require_explicit_consent(
    repo_path: str | Path,
    *,
    operation: str,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
) -> None:
    """Enforce airgap and explicit opt-in consent, raising on denial."""
    allowed, reason = check_repo_consent(
        repo_path,
        operation=operation,
        hub_dir=hub_dir,
        airgap=airgap,
        global_consent_path=global_consent_path,
        peer_repo=peer_repo,
    )
    if allowed:
        return
    if reason.startswith("airgap_blocked:"):
        source = reason.split(":", 1)[1] or "unknown"
        raise AirgapBlockedError(operation, source)
    raise ConsentRequiredError(
        operation,
        repo_path,
        message=(
            f"Federation operation '{operation}' requires explicit opt-in consent "
            f"(reason={reason}). Call grant_repo_consent() to opt in."
        ),
    )


__all__ = [
    "ConsentRecord",
    "StandingConsentCheck",
    "StandingConsentGrant",
    "canonicalize_repo_ref",
    "check_airgap_mode",
    "check_repo_consent",
    "check_standing_consent",
    "ensure_consent_git_exclude",
    "grant_repo_consent",
    "grant_standing_consent",
    "is_repo_opted_in",
    "list_standing_consents",
    "load_consent_record",
    "opt_in_federation",
    "record_consent_decision",
    "require_explicit_consent",
    "revoke_repo_consent",
    "revoke_standing_consent",
    "standing_consent_status",
]
