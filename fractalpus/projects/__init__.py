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
from .transfer import transfer_swarm

__all__ = [
    "MAILBOX_ACK_SCHEMA_VERSION",
    "MAILBOX_ENVELOPE_SCHEMA_VERSION",
    "MailboxError",
    "MailboxHygieneError",
    "MailboxValidationError",
    "ack_mailbox_message",
    "bootstrap_project",
    "discover_projects",
    "launch_project_l0",
    "read_mailbox_inbox",
    "resolve_project_id_for_repo",
    "send_mailbox_capsule",
    "transfer_swarm",
    "verify_mailbox_ack",
    "verify_mailbox_envelope",
]
