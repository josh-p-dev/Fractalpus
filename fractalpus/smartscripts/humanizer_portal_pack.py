"""Declarative ``smartscript.v2`` portal pack for the Sovereign Investigative Humanizer.

Defines ``investigative-humanizer-portal`` as a composed SmartScript-of-SmartScripts
chaining five explicit stages outside the Antigravity harness:

1. ``s0_claim_anchor`` — deterministic metric/PR/Honesty-Ladder extraction
2. ``parallel_readonly_investigator`` — OpenRouter parallel read-only repo tools
3. ``s1_audience_triage`` — Jev 1.16 S1 + S0 audience fatigue & metaphor selection
4. ``storyteller_composer`` — specialized narrative prompt on DeepSeek Flash
5. ``s0_fidelity_gate`` — secret/path leak & claim preservation verification
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
from pathlib import Path
from typing import Any

from fractalpus.humanizer.investigative_engine import (
    OPENROUTER_MODEL,
    investigate_and_humanize,
)
from fractalpus.smartscripts.pack_loader import load_declarative_pack

__all__ = [
    "INVESTIGATIVE_HUMANIZER_PORTAL_ID",
    "INVESTIGATIVE_HUMANIZER_PORTAL_SPEC",
    "PODCAST_LONGFORM_PORTAL_ID",
    "PODCAST_LONGFORM_PORTAL_SPEC",
    "get_investigative_humanizer_portal_spec",
    "get_podcast_longform_portal_spec",
    "run_investigative_humanizer_portal",
    "run_podcast_longform_portal",
]

INVESTIGATIVE_HUMANIZER_PORTAL_ID = "investigative-humanizer-portal"

def _load_portal_spec(portal_id: str) -> dict[str, Any]:
    spec = load_declarative_pack(portal_id)
    runtime = spec.get("runtime")
    if isinstance(runtime, dict):
        runtime["model"] = OPENROUTER_MODEL
    return spec


INVESTIGATIVE_HUMANIZER_PORTAL_SPEC: dict[str, Any] = _load_portal_spec(
    INVESTIGATIVE_HUMANIZER_PORTAL_ID
)


def get_investigative_humanizer_portal_spec() -> dict[str, Any]:
    """Return a copy of the declarative ``smartscript.v2`` portal specification."""
    return copy.deepcopy(INVESTIGATIVE_HUMANIZER_PORTAL_SPEC)


def run_investigative_humanizer_portal(
    *,
    topic: str,
    source_text: str,
    repo_root: Path | str = ".",
    metaphor: str | None = None,
    audience: str = "exhausted_founder",
    communication_profile: Mapping[str, Any] | None = None,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Execute the composed ``investigative-humanizer-portal`` SmartScript."""
    receipt = investigate_and_humanize(
        topic=topic,
        source_text=source_text,
        repo_root=repo_root,
        metaphor=metaphor,
        audience=audience,
        communication_profile=communication_profile,
        deterministic=deterministic,
    )
    receipt["portal_id"] = INVESTIGATIVE_HUMANIZER_PORTAL_ID
    receipt["portal_schema"] = "smartscript.v2"
    return receipt


PODCAST_LONGFORM_PORTAL_ID = "podcast-longform-portal"

PODCAST_LONGFORM_PORTAL_SPEC: dict[str, Any] = _load_portal_spec(
    PODCAST_LONGFORM_PORTAL_ID
)


def get_podcast_longform_portal_spec() -> dict[str, Any]:
    """Return a deep copy of the declarative ``smartscript.v2`` podcast portal spec."""
    return copy.deepcopy(PODCAST_LONGFORM_PORTAL_SPEC)


def run_podcast_longform_portal(**kwargs: Any) -> dict[str, Any]:
    """Execute the composed ``podcast-longform-portal`` SmartScript."""
    from fractalpus.humanizer.longform_podcast_portal import (
        produce_longform_podcast,
    )

    receipt = produce_longform_podcast(**kwargs)
    receipt["portal_id"] = PODCAST_LONGFORM_PORTAL_ID
    receipt["portal_schema"] = "smartscript.v2"
    return receipt
