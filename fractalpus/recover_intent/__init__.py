"""Wave-4C autonomic ``recover-intent`` SessionStart trigger & Living MCP parity."""

from __future__ import annotations

from fractalpus.recover_intent.mcp_parity import (
    REQUIRED_WAVE4_ORGANS,
    verify_wave4_mcp_parity,
)
from fractalpus.recover_intent.session_trigger import (
    AUTO_TRIGGER_LOCK_REL_PATH,
    DEFAULT_DEBOUNCE_SECONDS,
    RecoverIntentAutoTriggerReceiptV1,
    evaluate_and_trigger_recover_intent,
    maybe_trigger_recover_intent_on_session_start,
)

__all__ = [
    "AUTO_TRIGGER_LOCK_REL_PATH",
    "DEFAULT_DEBOUNCE_SECONDS",
    "REQUIRED_WAVE4_ORGANS",
    "RecoverIntentAutoTriggerReceiptV1",
    "evaluate_and_trigger_recover_intent",
    "maybe_trigger_recover_intent_on_session_start",
    "verify_wave4_mcp_parity",
]
