"""Fractalpus Core Comms v2 public package surface.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from .auto_push import (
    PR_URL_RE,
    handle_auto_push_event,
    handle_event,
    handle_post_tool_or_stop,
)
from .coalescer import (
    DEFAULT_MILESTONE_BATCH_SIZE,
    DigestCoalescer,
    append_digest,
    flush_digest,
    list_pending_digests,
)
from .directory import (
    discover_shift_cards,
    drain_inbox,
    drain_inbox_for_session_start,
    drain_urgent_inbox,
    get_inbox_cursor,
    get_rotation_journal,
    list_inbox,
    load_directory,
    rebind_logical_role,
    register_entry,
    resolve_address,
    resolve_comms_ops_dir,
    spool_to_inbox,
    subscribe_topic,
    unregister_entry,
    unsubscribe_topic,
)
from .envelope import (
    DEFAULT_PRIORITY_BY_KIND,
    CommsEnvelopeV1,
    EnvelopeKind,
    EnvelopePriority,
    make_envelope,
    redact_payload,
)
from .router import default_live_transport, route_envelope, send_comms_message

__all__ = [
    "CommsEnvelopeV1",
    "DEFAULT_MILESTONE_BATCH_SIZE",
    "DEFAULT_PRIORITY_BY_KIND",
    "DigestCoalescer",
    "EnvelopeKind",
    "EnvelopePriority",
    "PR_URL_RE",
    "append_digest",
    "default_live_transport",
    "discover_shift_cards",
    "drain_inbox",
    "drain_inbox_for_session_start",
    "drain_urgent_inbox",
    "flush_digest",
    "get_inbox_cursor",
    "get_rotation_journal",
    "handle_auto_push_event",
    "handle_event",
    "handle_post_tool_or_stop",
    "list_inbox",
    "list_pending_digests",
    "load_directory",
    "make_envelope",
    "rebind_logical_role",
    "redact_payload",
    "register_entry",
    "resolve_address",
    "resolve_comms_ops_dir",
    "route_envelope",
    "send_comms_message",
    "spool_to_inbox",
    "subscribe_topic",
    "unregister_entry",
    "unsubscribe_topic",
]
