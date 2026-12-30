"""Declarative multi-round native `ask_question` onboarding schemas for all 10 user-facing skills."""

from __future__ import annotations

import copy
from typing import Any

SUPPORTED_SKILLS: tuple[str, ...] = (
    "podcast",
    "fractalpus",
    "init-org",
    "status",
    "upgrade",
    "setup-keys",
    "recover-intent",
    "exorcise",
    "ghost_hands",
    "smartscripts",
)

DEFAULT_PODCAST_HOST_POOL: tuple[str, ...] = ("Maya", "Leo", "Nova", "Kai")

LENGTH_PRESET_BOUNDS: dict[str, tuple[int, int]] = {
    "quick_memo": (3, 5),
    "commute": (10, 15),
    "deep_dive": (25, 45),
    "marathon": (45, 60),
}


def default_hosts_for_count(count: int) -> list[str]:
    """Return deterministic default host names for a given host count."""
    n = max(1, int(count))
    if n <= len(DEFAULT_PODCAST_HOST_POOL):
        return list(DEFAULT_PODCAST_HOST_POOL[:n])
    hosts = list(DEFAULT_PODCAST_HOST_POOL)
    for idx in range(len(DEFAULT_PODCAST_HOST_POOL) + 1, n + 1):
        hosts.append(f"Host{idx}")
    return hosts


SKILL_SCHEMAS: dict[str, dict[str, Any]] = {
    "podcast": {
        "skill": "podcast",
        "title": "Podcast Generator Preferences",
        "description": "Configure hosts, scope, length, tone, technical depth, TTS voice, and save scope.",
        "defaults": {
            "host_count": 2,
            "hosts": ["Maya", "Leo"],
            "scope": "recent_git",
            "length_preset": "commute",
            "min_minutes": 10,
            "max_minutes": 15,
            "tone": "sharp_banter",
            "technical_level": "staff_engineer",
            "tts_provider": "auto",
            "metaphor_pack": "auto",
            "output_dir": ".ops/podcasts",
            "save_scope": "repo",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Format, Scope & Length",
                "questions": [
                    {
                        "key": "host_count",
                        "question": "How many hosts should be on the episode?",
                        "options": [
                            "(Recommended) Two-host banter duo (Maya & Leo)",
                            "Solo voice memo (1 host)",
                            "Three-host panel (Maya, Leo & Nova)",
                            "Four-host roundtable (Maya, Leo, Nova & Kai)",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Two-host banter duo (Maya & Leo)": 2,
                            "Solo voice memo (1 host)": 1,
                            "Three-host panel (Maya, Leo & Nova)": 3,
                            "Four-host roundtable (Maya, Leo, Nova & Kai)": 4,
                        },
                    },
                    {
                        "key": "scope",
                        "question": "What should this episode cover?",
                        "options": [
                            "(Recommended) Recent commits & PRs",
                            "Whole repository architecture & state",
                            "Latest swarm wave / session recap",
                            "Specific files, PRs, or topic",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Recent commits & PRs": "recent_git",
                            "Whole repository architecture & state": "repo_walkthrough",
                            "Latest swarm wave / session recap": "swarm_recap",
                            "Specific files, PRs, or topic": "specific_topic",
                        },
                    },
                    {
                        "key": "length_preset",
                        "question": "How long should the episode be?",
                        "options": [
                            "(Recommended) Commute (10-15 min)",
                            "Quick voice memo (3-5 min)",
                            "Deep dive (25-45 min)",
                            "Marathon (45-60 min)",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Commute (10-15 min)": "commute",
                            "Quick voice memo (3-5 min)": "quick_memo",
                            "Deep dive (25-45 min)": "deep_dive",
                            "Marathon (45-60 min)": "marathon",
                        },
                    },
                ],
            },
            {
                "round": 2,
                "title": "Tone, Depth & Metaphors",
                "questions": [
                    {
                        "key": "tone",
                        "question": "What vibe and tone do you want?",
                        "options": [
                            "(Recommended) Sharp engineering banter",
                            "Crisp executive briefing",
                            "Skeptical deep-dive",
                            "Brutal honesty roast",
                            "Calm late-night walk",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Sharp engineering banter": "sharp_banter",
                            "Crisp executive briefing": "executive_brief",
                            "Skeptical deep-dive": "skeptical_deep_dive",
                            "Brutal honesty roast": "brutal_honesty",
                            "Calm late-night walk": "calm_walk",
                        },
                    },
                    {
                        "key": "technical_level",
                        "question": "What technical depth should the hosts aim for?",
                        "options": [
                            "(Recommended) Staff engineer",
                            "Founder / big-picture",
                            "Deep systems / internals",
                            "Mixed — accessible intro + deep dive",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Staff engineer": "staff_engineer",
                            "Founder / big-picture": "founder",
                            "Deep systems / internals": "deep_systems",
                            "Mixed — accessible intro + deep dive": "mixed",
                        },
                    },
                    {
                        "key": "metaphor_pack",
                        "question": "Which analogy style should hosts use when explaining systems?",
                        "options": [
                            "(Recommended) Auto-pick best fit",
                            "Living organism",
                            "Busy kitchen",
                            "Formula 1 pit crew",
                            "No metaphors — keep it literal",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Auto-pick best fit": "auto",
                            "Living organism": "organism",
                            "Busy kitchen": "kitchen",
                            "Formula 1 pit crew": "pit_crew",
                            "No metaphors — keep it literal": "none",
                        },
                    },
                ],
            },
            {
                "round": 3,
                "title": "Voice Engine & Persistence",
                "questions": [
                    {
                        "key": "tts_provider",
                        "question": "Which voice engine should render the audio?",
                        "options": [
                            "(Recommended) Auto-detect best local/cloud TTS",
                            "Local Kokoro-82M GPU/CPU ($0)",
                            "Cloud Gemini 3.8 Multi-Speaker TTS",
                            "Cloud OpenAI TTS",
                            "Cloud ElevenLabs",
                            "Local OS voice ($0, zero setup)",
                            "Script & show notes only — no audio",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Auto-detect best local/cloud TTS": "auto",
                            "Local Kokoro-82M GPU/CPU ($0)": "kokoro_local",
                            "Cloud Gemini 3.8 Multi-Speaker TTS": "gemini_tts",
                            "Cloud OpenAI TTS": "openai_tts",
                            "Cloud ElevenLabs": "elevenlabs_tts",
                            "Local OS voice ($0, zero setup)": "os_native",
                            "Script & show notes only — no audio": "script_only",
                        },
                    },
                    {
                        "key": "save_scope",
                        "question": "Where should these podcast preferences be saved?",
                        "options": [
                            "(Recommended) Save for this repository",
                            "Save globally for all my repos",
                            "One-time for this run only",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Save for this repository": "repo",
                            "Save globally for all my repos": "global",
                            "One-time for this run only": "once",
                        },
                    },
                ],
            },
        ],
    },
    "fractalpus": {
        "skill": "fractalpus",
        "title": "Fractalpus Project Lead Preferences",
        "description": "Configure how your pinned [L0] project lead starts and hands off missions.",
        "defaults": {
            "launch_style": "explore_and_align",
            "autonomy_check": "confirm_on_first_run",
            "auto_archive_bootstrap": True,
            "save_scope": "repo",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Launch & Handoff Behavior",
                "questions": [
                    {
                        "key": "launch_style",
                        "question": "How should your pinned project lead start new missions?",
                        "options": [
                            "(Recommended) Explore context & align briefly first",
                            "Jump straight to execution immediately",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Explore context & align briefly first": "explore_and_align",
                            "Jump straight to execution immediately": "jump_straight",
                        },
                    },
                    {
                        "key": "autonomy_check",
                        "question": "When should we check your autonomy profile?",
                        "options": [
                            "(Recommended) Confirm on first run, then remember",
                            "Always ask before launching waves",
                            "Never ask — trust repo config",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Confirm on first run, then remember": "confirm_on_first_run",
                            "Always ask before launching waves": "always_ask",
                            "Never ask — trust repo config": "trust_config",
                        },
                    },
                    {
                        "key": "auto_archive_bootstrap",
                        "question": "Auto-archive the starter chat once the pinned lead takes over?",
                        "options": [
                            "(Recommended) Yes — keep sidebar clean",
                            "No — leave the starter chat open",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Yes — keep sidebar clean": True,
                            "No — leave the starter chat open": False,
                        },
                    },
                    {
                        "key": "save_scope",
                        "question": "Where should these preferences be saved?",
                        "options": [
                            "(Recommended) Save for this repository",
                            "Save globally for all my repos",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Save for this repository": "repo",
                            "Save globally for all my repos": "global",
                        },
                    },
                ],
            }
        ],
    },
    "init-org": {
        "skill": "init-org",
        "title": "Repository Onboarding Preferences",
        "description": "Configure autonomy profile, optional features, and worktree placement.",
        "defaults": {
            "autonomy_profile": "balanced",
            "enabled_features": ["autopilot", "ghost_hands"],
            "worktree_drive": "same_as_repo",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Autonomy & Feature Toggles",
                "questions": [
                    {
                        "key": "autonomy_profile",
                        "question": "Which autonomy profile should this repository use?",
                        "options": [
                            "(Recommended) balanced — autonomous within guardrails",
                            "careful — ask before merges and major waves",
                            "high — fast parallel execution with minimal prompts",
                            "ultra-aggro — maximum parallel throughput",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) balanced — autonomous within guardrails": "balanced",
                            "careful — ask before merges and major waves": "careful",
                            "high — fast parallel execution with minimal prompts": "high",
                            "ultra-aggro — maximum parallel throughput": "ultra-aggro",
                        },
                    },
                    {
                        "key": "enabled_features",
                        "question": "Which optional capabilities would you like enabled?",
                        "options": [
                            "(Recommended) Autopilot watchdog",
                            "Auto-Upgrade",
                            "Release Train",
                            "Ghost Hands",
                            "Codex Hooks",
                        ],
                        "is_multi_select": True,
                        "value_map": {
                            "(Recommended) Autopilot watchdog": "autopilot",
                            "Auto-Upgrade": "auto_upgrade",
                            "Release Train": "release_train",
                            "Ghost Hands": "ghost_hands",
                            "Codex Hooks": "codex_hooks",
                        },
                    },
                    {
                        "key": "worktree_drive",
                        "question": "Where should isolated git worktrees be created?",
                        "options": [
                            "(Recommended) Same drive / parent folder as the repo",
                            "Dedicated fast scratch drive",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Same drive / parent folder as the repo": "same_as_repo",
                            "Dedicated fast scratch drive": "custom_drive",
                        },
                    },
                ],
            }
        ],
    },
    "status": {
        "skill": "status",
        "title": "Status Summary Preferences",
        "description": "Configure how much detail /status prints and whether it checks PRs and disk hygiene.",
        "defaults": {
            "detail_level": "crisp_summary",
            "include_prs_and_disk": True,
        },
        "rounds": [
            {
                "round": 1,
                "title": "Status Output",
                "questions": [
                    {
                        "key": "detail_level",
                        "question": "How detailed should your status reports be?",
                        "options": [
                            "(Recommended) Crisp plain-English summary",
                            "Detailed diagnostics & daemon telemetry",
                            "Machine-readable JSON only",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Crisp plain-English summary": "crisp_summary",
                            "Detailed diagnostics & daemon telemetry": "detailed_diagnostics",
                            "Machine-readable JSON only": "json_only",
                        },
                    },
                    {
                        "key": "include_prs_and_disk",
                        "question": "Include open PRs and worktree/disk hygiene checks?",
                        "options": [
                            "(Recommended) Yes — show open PRs and disk health",
                            "No — keep it minimal and fast",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Yes — show open PRs and disk health": True,
                            "No — keep it minimal and fast": False,
                        },
                    },
                ],
            }
        ],
    },
    "upgrade": {
        "skill": "upgrade",
        "title": "Upgrade Preferences",
        "description": "Configure Fractalpus upgrade source, install mode, and auto-upgrade cadence.",
        "defaults": {
            "upgrade_source": "latest_release",
            "install_mode": "copy",
            "auto_upgrade_policy": "off",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Upgrade Channel & Policy",
                "questions": [
                    {
                        "key": "upgrade_source",
                        "question": "Which release channel should /upgrade pull from?",
                        "options": [
                            "(Recommended) Latest stable release",
                            "Track upstream main branch",
                            "Install from local main checkout",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Latest stable release": "latest_release",
                            "Track upstream main branch": "track_main",
                            "Install from local main checkout": "local_main",
                        },
                    },
                    {
                        "key": "install_mode",
                        "question": "How should plugin files be installed?",
                        "options": [
                            "(Recommended) Copy files (safest on Windows)",
                            "Symlink directly to checkout",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Copy files (safest on Windows)": "copy",
                            "Symlink directly to checkout": "symlink",
                        },
                    },
                    {
                        "key": "auto_upgrade_policy",
                        "question": "Should Fractalpus check for upgrades automatically?",
                        "options": [
                            "(Recommended) Off — upgrade only when I ask",
                            "Check every 15 minutes in the background",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Off — upgrade only when I ask": "off",
                            "Check every 15 minutes in the background": "every_15m",
                        },
                    },
                ],
            }
        ],
    },
    "setup-keys": {
        "skill": "setup-keys",
        "title": "API Key Setup Preferences",
        "description": "Choose which providers you want to configure and where keys are stored (never in git).",
        "defaults": {
            "providers": ["openrouter", "jev"],
            "persistence_scope": "global",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Providers & Secret Storage",
                "questions": [
                    {
                        "key": "providers",
                        "question": "Which API providers do you want to configure?",
                        "options": [
                            "(Recommended) OpenRouter",
                            "Hosted Jev",
                            "Gemini API (Cloud TTS & multimodal)",
                            "OpenAI / ElevenLabs TTS",
                        ],
                        "is_multi_select": True,
                        "value_map": {
                            "(Recommended) OpenRouter": "openrouter",
                            "Hosted Jev": "jev",
                            "Gemini API (Cloud TTS & multimodal)": "gemini_tts",
                            "OpenAI / ElevenLabs TTS": "openai_elevenlabs_tts",
                        },
                    },
                    {
                        "key": "persistence_scope",
                        "question": "Where should secret references be stored (always outside git)?",
                        "options": [
                            "(Recommended) Global ~/.fractalpus/secrets.json",
                            "Repo-local gitignored .ops/secrets.json",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Global ~/.fractalpus/secrets.json": "global",
                            "Repo-local gitignored .ops/secrets.json": "repo_local",
                        },
                    },
                ],
            }
        ],
    },
    "recover-intent": {
        "skill": "recover-intent",
        "title": "Intent Recovery Preferences",
        "description": "Configure which history sources /recover-intent inspects and how deep the report goes.",
        "defaults": {
            "transcript_source": "auto_repo_scoped",
            "output_depth": "executive_gaps",
        },
        "rounds": [
            {
                "round": 1,
                "title": "History Scope & Report Depth",
                "questions": [
                    {
                        "key": "transcript_source",
                        "question": "Which sources should /recover-intent harvest?",
                        "options": [
                            "(Recommended) Auto repo-scoped transcripts + git",
                            "Git history and docs only",
                            "Ask me every time",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Auto repo-scoped transcripts + git": "auto_repo_scoped",
                            "Git history and docs only": "git_and_docs_only",
                            "Ask me every time": "ask_every_time",
                        },
                    },
                    {
                        "key": "output_depth",
                        "question": "How thorough should the recovered intent report be?",
                        "options": [
                            "(Recommended) Executive gaps summary",
                            "Full audit plus actionable execution plan",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Executive gaps summary": "executive_gaps",
                            "Full audit plus actionable execution plan": "full_audit_plus_plan",
                        },
                    },
                ],
            }
        ],
    },
    "exorcise": {
        "skill": "exorcise",
        "title": "Repository Exorcism Preferences",
        "description": "Configure cleanup aggressiveness and safety archive tagging.",
        "defaults": {
            "aggressiveness": "balanced_safe",
            "always_archive_tag": True,
        },
        "rounds": [
            {
                "round": 1,
                "title": "Cleanup Policy & Safety",
                "questions": [
                    {
                        "key": "aggressiveness",
                        "question": "How aggressive should /exorcise be when pruning outdated cruft?",
                        "options": [
                            "(Recommended) Balanced & safe — preserve real invariants",
                            "Hyper-aggressive de-sandbagging",
                            "Read-only audit report only",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Balanced & safe — preserve real invariants": "balanced_safe",
                            "Hyper-aggressive de-sandbagging": "hyper_aggressive_desandbag",
                            "Read-only audit report only": "read_only_report",
                        },
                    },
                    {
                        "key": "always_archive_tag",
                        "question": "Always create a git archive tag before pruning anything?",
                        "options": [
                            "(Recommended) Yes — create a recovery tag first",
                            "No — skip archive tag",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Yes — create a recovery tag first": True,
                            "No — skip archive tag": False,
                        },
                    },
                ],
            }
        ],
    },
    "ghost_hands": {
        "skill": "ghost_hands",
        "title": "Ghost Hands Preferences",
        "description": "Configure desktop isolation, browser mode, and visual grounding.",
        "defaults": {
            "desktop_isolation": "isolated_hdesk",
            "browser_mode": "auto_dual",
            "visual_grounding": "auto_jev_if_keyed",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Desktop, Browser & Vision",
                "questions": [
                    {
                        "key": "desktop_isolation",
                        "question": "How should Ghost Hands isolate desktop automation?",
                        "options": [
                            "(Recommended) Isolated hidden desktop (zero cursor theft)",
                            "Watchable virtual desktop",
                            "Browser-only (no native desktop control)",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Isolated hidden desktop (zero cursor theft)": "isolated_hdesk",
                            "Watchable virtual desktop": "watchable_vd",
                            "Browser-only (no native desktop control)": "browser_only",
                        },
                    },
                    {
                        "key": "browser_mode",
                        "question": "Which browser mode should Ghost Hands use?",
                        "options": [
                            "(Recommended) Auto dual (parallel swarm + attach when needed)",
                            "Attach to my existing browser session",
                            "Persistent isolated swarm browser",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Auto dual (parallel swarm + attach when needed)": "auto_dual",
                            "Attach to my existing browser session": "attach_user",
                            "Persistent isolated swarm browser": "persistent_swarm",
                        },
                    },
                    {
                        "key": "visual_grounding",
                        "question": "How should Ghost Hands ground UI elements visually?",
                        "options": [
                            "(Recommended) Auto use hosted Jev vision if keyed, else local",
                            "Local-only (DOM / accessibility tree / OCR)",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Auto use hosted Jev vision if keyed, else local": "auto_jev_if_keyed",
                            "Local-only (DOM / accessibility tree / OCR)": "local_only",
                        },
                    },
                ],
            }
        ],
    },
    "smartscripts": {
        "skill": "smartscripts",
        "title": "SmartScripts Preferences",
        "description": "Configure default SmartScripts workflow mode and promotion tier.",
        "defaults": {
            "workflow_mode": "record_and_compile",
            "promotion_tier": "tier1_repo_local",
        },
        "rounds": [
            {
                "round": 1,
                "title": "Workflow & Promotion",
                "questions": [
                    {
                        "key": "workflow_mode",
                        "question": "What should /smartscripts do by default?",
                        "options": [
                            "(Recommended) Record and compile a reusable workflow",
                            "List and run existing SmartScripts",
                            "Run SmartScripts doctor health check",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Record and compile a reusable workflow": "record_and_compile",
                            "List and run existing SmartScripts": "list_and_run",
                            "Run SmartScripts doctor health check": "doctor_check",
                        },
                    },
                    {
                        "key": "promotion_tier",
                        "question": "Where should newly promoted SmartScripts live by default?",
                        "options": [
                            "(Recommended) Tier 1 — repo-local",
                            "Tier 2 — machine-local across repos",
                        ],
                        "is_multi_select": False,
                        "value_map": {
                            "(Recommended) Tier 1 — repo-local": "tier1_repo_local",
                            "Tier 2 — machine-local across repos": "tier2_machine_local",
                        },
                    },
                ],
            }
        ],
    },
}


def get_skill_schema(skill: str) -> dict[str, Any]:
    """Return a deep copy of the declarative schema for a supported skill."""
    key = skill.strip().lower()
    if key not in SKILL_SCHEMAS:
        raise ValueError(f"Unknown skill '{skill}'. Supported: {', '.join(SUPPORTED_SKILLS)}")
    return copy.deepcopy(SKILL_SCHEMAS[key])


def get_skill_defaults(skill: str) -> dict[str, Any]:
    """Return a deep copy of default config values for a supported skill."""
    schema = get_skill_schema(skill)
    return copy.deepcopy(schema["defaults"])


def get_schema_question_keys(skill: str) -> list[str]:
    """Return ordered question keys defined in a skill's onboarding rounds."""
    schema = get_skill_schema(skill)
    keys: list[str] = []
    for rnd in schema["rounds"]:
        for q in rnd["questions"]:
            keys.append(str(q["key"]))
    return keys


def build_onboarding_plan(
    skill: str,
    *,
    existing_config: dict[str, Any] | None = None,
    nl_overrides: dict[str, Any] | None = None,
    onboarded: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Build a multi-round onboarding plan, skipping questions already answered."""
    schema = get_skill_schema(skill)
    existing = existing_config or {}
    overrides = nl_overrides or {}

    if onboarded and not force:
        all_keys = [q["key"] for rnd in schema["rounds"] for q in rnd["questions"]]
        return {
            "skill": schema["skill"],
            "needs_onboarding": False,
            "skipped_keys": all_keys,
            "rounds": [],
        }

    skipped_keys: list[str] = []
    planned_rounds: list[dict[str, Any]] = []

    for rnd in schema["rounds"]:
        remaining_questions: list[dict[str, Any]] = []
        for q in rnd["questions"]:
            q_key = q["key"]
            has_override = q_key in overrides and overrides[q_key] is not None
            has_existing = (not force) and (q_key in existing and existing[q_key] is not None)
            if has_override or has_existing:
                skipped_keys.append(q_key)
                continue
            remaining_questions.append(q)
        if remaining_questions:
            planned_rounds.append(
                {
                    "round": len(planned_rounds) + 1,
                    "title": rnd["title"],
                    "questions": remaining_questions,
                }
            )

    return {
        "skill": schema["skill"],
        "needs_onboarding": bool(planned_rounds),
        "skipped_keys": skipped_keys,
        "rounds": planned_rounds,
    }
