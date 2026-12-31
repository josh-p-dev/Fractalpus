"""Multi-project Antigravity discovery, bootstrap, launch, mailbox, and swarm transfer."""
from __future__ import annotations

from .bootstrap import bootstrap_project
from .discovery import discover_projects, resolve_project_id_for_repo
from .launcher import launch_project_l0
from .mailbox import (
    MAILBOX_ACK_SCHEMA_VERSION,
    MAILBOX_ENVELOPE_SCHEMA_VERSION,
    MailboxError,
    MailboxHygieneError,
    MailboxValidationError,
    ack_mailbox_message,
    read_mailbox_inbox,
    send_mailbox_capsule,
    verify_mailbox_ack,
    verify_mailbox_envelope,
)
from .multi_repo_health_snapshot import (
    MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION,
    collect_multi_repo_health_snapshot,
    format_multi_repo_health_snapshot,
)
from .transfer import transfer_swarm

__all__ = [
    "MAILBOX_ACK_SCHEMA_VERSION",
    "MAILBOX_ENVELOPE_SCHEMA_VERSION",
    "MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION",
    "MailboxError",
    "MailboxHygieneError",
    "MailboxValidationError",
    "ack_mailbox_message",
    "bootstrap_project",
    "collect_multi_repo_health_snapshot",
    "discover_projects",
    "format_multi_repo_health_snapshot",
    "launch_project_l0",
    "read_mailbox_inbox",
    "resolve_project_id_for_repo",
    "send_mailbox_capsule",
    "transfer_swarm",
    "verify_mailbox_ack",
    "verify_mailbox_envelope",
]
