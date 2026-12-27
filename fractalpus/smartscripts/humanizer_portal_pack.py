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

INVESTIGATIVE_HUMANIZER_PORTAL_SPEC: dict[str, Any] = {
    "schema": "smartscript.v2",
    "id": INVESTIGATIVE_HUMANIZER_PORTAL_ID,
    "name": "Sovereign Investigative Humanizer Portal",
    "standalone_outside_harness": True,
    "runtime": {
        "provider": "openrouter",
        "model": OPENROUTER_MODEL,
        "parallel_tool_calls": True,
        "offline_fallback": "blood_s0_deterministic",
    },
    "stages": [
        {
            "id": "s0_claim_anchor",
            "tier": "S0",
            "kind": "deterministic_blood",
            "entrypoint": "fractalpus.humanizer.investigative_engine:anchor_factual_claims",
            "depends_on": [],
            "description": "Extract numerical metrics, PR/issue IDs, and Honesty Ladder states.",
        },
        {
            "id": "parallel_readonly_investigator",
            "tier": "S2_embedded",
            "kind": "openrouter_parallel_tools",
            "entrypoint": "fractalpus.humanizer.investigative_engine:run_readonly_investigation",
            "depends_on": ["s0_claim_anchor"],
            "tools": [
                "read_repo_excerpt",
                "git_recent_commits",
                "read_mission_state",
                "search_repo_pattern",
            ],
            "sandbox": {
                "read_only": True,
                "block_path_traversal": True,
                "block_secret_files": True,
                "scrub_egress": True,
            },
        },
        {
            "id": "s1_audience_triage",
            "tier": "S1",
            "kind": "jev_s1_with_s0_fallback",
            "entrypoint": "fractalpus.humanizer.investigative_engine:triage_audience_and_metaphor",
            "depends_on": ["parallel_readonly_investigator"],
            "description": "Score jargon density, audience fatigue, and select active extensible metaphor.",
        },
        {
            "id": "storyteller_composer",
            "tier": "S2_embedded",
            "kind": "openrouter_storyteller",
            "entrypoint": "fractalpus.humanizer.investigative_engine:compose_narrative_prose",
            "depends_on": ["s0_claim_anchor", "parallel_readonly_investigator", "s1_audience_triage"],
            "description": "Synthesize warm, metaphor-coherent prose preserving all anchored receipts.",
        },
        {
            "id": "s0_fidelity_gate",
            "tier": "S0",
            "kind": "deterministic_blood",
            "entrypoint": "fractalpus.humanizer.investigative_engine:verify_claim_preservation",
            "depends_on": ["s0_claim_anchor", "storyteller_composer"],
            "description": "Verify zero secret/user-path leaks and compute claims_preserved_ratio.",
        },
    ],
}


def get_investigative_humanizer_portal_spec() -> dict[str, Any]:
    """Return a copy of the declarative ``smartscript.v2`` portal specification."""
    return dict(INVESTIGATIVE_HUMANIZER_PORTAL_SPEC)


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

PODCAST_LONGFORM_PORTAL_SPEC: dict[str, Any] = {
    "schema": "smartscript.v2",
    "id": PODCAST_LONGFORM_PORTAL_ID,
    "name": "Longform Anti-Slop Podcast Portal",
    "standalone_outside_harness": True,
    "runtime": {
        "provider": "openrouter",
        "model": OPENROUTER_MODEL,
        "offline_fallback": "blood_s0_deterministic",
    },
    "stages": [
        {
            "id": "stage_1_repo_investigation",
            "tier": "S0+S2_embedded",
            "kind": "readonly_repo_investigation",
            "entrypoint": "fractalpus.humanizer.longform_podcast_portal:produce_longform_podcast",
            "depends_on": [],
            "description": "Collect grounded repository evidence and anchored claims via S0 + S2_embedded tools.",
        },
        {
            "id": "stage_2_showrunner_outline",
            "tier": "S0",
            "kind": "deterministic_blood",
            "entrypoint": "fractalpus.podcast.pipeline:plan_episode",
            "depends_on": ["stage_1_repo_investigation"],
            "description": "Build structured episode outline and chapter word budgets via plan_episode.",
        },
        {
            "id": "stage_3_chapter_dialogue",
            "tier": "S2_embedded",
            "kind": "openrouter_chapter_writer",
            "entrypoint": "fractalpus.humanizer.longform_podcast_portal:produce_longform_podcast",
            "depends_on": ["stage_2_showrunner_outline"],
            "description": "Generate chapter dialogue honoring word budget and retired metaphors.",
        },
        {
            "id": "stage_4_anti_slop_gate",
            "tier": "S0",
            "kind": "deterministic_blood",
            "entrypoint": "fractalpus.humanizer.anti_slop_prose_gate:ProseSlopAuditor",
            "depends_on": ["stage_3_chapter_dialogue"],
            "description": "Audit prose with ProseSlopAuditor and run targeted line-rewrite repair loop.",
        },
        {
            "id": "stage_5_jev_listenability",
            "tier": "S1",
            "kind": "jev_s1_fail_open",
            "entrypoint": "fractalpus.humanizer.longform_podcast_portal:produce_longform_podcast",
            "depends_on": ["stage_4_anti_slop_gate"],
            "description": "Run fail-open Jev 1.16.0 listenability check on repaired dialogue.",
        },
        {
            "id": "stage_6_render_and_verify",
            "tier": "S0",
            "kind": "deterministic_blood",
            "entrypoint": "fractalpus.podcast.pipeline:render_episode",
            "depends_on": ["stage_5_jev_listenability"],
            "description": "Render episode via render_episode and emit fail-closed verification receipt.",
        },
    ],
}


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
