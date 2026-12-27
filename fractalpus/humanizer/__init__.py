"""Composable Blood-first humanizer bridge for translating engineering jargon."""

from __future__ import annotations

from fractalpus.humanizer.anti_slop_prose_gate import (
    ProseSlopAuditor,
    audit_prose_slop,
)
from fractalpus.humanizer.bridge import (
    METAPHOR_PACKS,
    build_dialogue,
    discover_native_binary,
    get_metaphor_pack,
    score_text,
    translate_text,
)
from fractalpus.humanizer.longform_podcast_portal import (
    produce_longform_podcast,
)

__all__ = [
    "METAPHOR_PACKS",
    "ProseSlopAuditor",
    "audit_prose_slop",
    "build_dialogue",
    "discover_native_binary",
    "get_metaphor_pack",
    "produce_longform_podcast",
    "score_text",
    "translate_text",
]
