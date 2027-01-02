"""Dynamic `/guide` Superpower Navigator live scoring, plumbing exclusion, and command verification.

Pure Python 3.10+ stdlib cell wired into ``surface_catalog.build_recommended_untapped()``.
Zero circular imports: MUST NOT import ``fractalpus.capability_discovery``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.skill_prefs.store import load_prefs_file, resolve_repo_prefs_path

_SKILL_CMD_RE = re.compile(r"^\[[^\]]+\]\(slashCommand;([A-Za-z0-9_.-]+)\)(?:\s+.*)?$")
_SMARTSCRIPT_CMD_RE = re.compile(r"^fractalpus\s+smartscripts\s+run\s+([A-Za-z0-9_.-]+)(?:\s+.*)?$")
_CLI_CMD_RE = re.compile(r"^fractalpus\s+([A-Za-z0-9_-]+)(?:\s+.*)?$")

_INTERNAL_EXACT_IDS: frozenset[str] = frozenset({
    "bus",
    "heartbeat",
    "pcp-hook",
    "pcp_hook",
    "pcp-hooks",
    "pcp_hooks",
    "pcp",
    "l0",
    "l1",
    "l2",
    "l3",
    "chief-of-staff",
    "ops-delegate",
    "shatter",
    "daemon",
    "autopilot",
    "supervisor-daemon",
    "watchdog",
    "orphan-sweep",
    "lease",
    "merkle",
    "wal-miner",
    "hook-bench",
    "native-bench",
    "native-cutover",
    "native-hygiene",
    "installer-slo-chaos",
    "upgrade-chaos",
    "multistack-crucible",
    "onboarding-crucible",
    "lifecycle-consumption",
    "hemorrhage-governor",
    "host-governor",
    "hub-scale",
    "hud-receipts",
    "intervention-credit",
    "meld-sync",
    "metabolic",
    "perturbation",
    "pqc",
    "pqc-release-verify",
    "pre-pr-antibodies",
    "prior-art-gate",
    "profile-guard",
    "proprioception",
    "reachability",
    "release-precut-gate",
    "release-sim",
    "release-train",
    "routing-calibration",
    "rsi-gate-synth",
    "rubric-antibodies",
    "s2-floor-activate",
    "s2-floor-status",
    "shelfware-gate",
    "showcase-airlock",
    "smartscript-compound",
    "smartscript-heal",
    "smartscript-native",
    "smartscripts-preflight",
    "speculative",
    "wheel-purity",
    "wire-mesh",
    "witness-audit",
    "work-market",
    "worktree-gc",
    "worktree-pool",
    "headless-spawn",
    "handoff-compress",
    "handoff-verify",
    "hardware-probe",
    "harness",
    "fleet_recompile_guard",
    "cli",
    "override",
    "packaging-parity",
    "replay-card",
    "triad-smartscripts",
    "verify-falsify",
    "voi-plan",
    "sale-dala",
    "new",
    "help",
    "start",
    "mcp",
    "mcp-install",
    "skill-config",
    "smartscript-catalog",
    "stack-detect",
    "stack-profile",
    "keys",
    "intel",
    "lab",
    "projects",
    "profile",
    "routing",
    "scorecard",
    "shift",
    "ui",
})

_INTERNAL_PREFIXES: tuple[str, ...] = (
    "bus-",
    "bus_",
    "heartbeat",
    "pcp-hook",
    "pcp_hook",
    "internal-",
    "internal_",
    "debug-",
    "debug_",
    "smoke-",
    "smoke_",
    "chaos-",
    "chaos_",
    "hook-",
    "hook_",
    "daemon-",
    "daemon_",
    "supervisor-",
    "supervisor_",
    "watchdog-",
    "watchdog_",
    "eval-",
    "eval_",
    "bench-",
    "bench_",
    "crucible-",
    "crucible_",
    "gate-",
    "gate_",
)

_INTERNAL_SUFFIXES: tuple[str, ...] = (
    "-gate",
    "_gate",
    "-hook",
    "_hook",
    "-hooks",
    "_hooks",
    "-daemon",
    "_daemon",
    "-watchdog",
    "_watchdog",
    "-crucible",
    "_crucible",
    "-chaos",
    "_chaos",
    "-bench",
    "_bench",
    "-probe",
    "_probe",
    "-sweep",
    "_sweep",
    "-antibody",
    "_antibody",
    "-antibodies",
    "_antibodies",
    "-guard",
    "_guard",
    "_internal",
    "-internal",
)

_INTERNAL_DESC_MARKERS: tuple[str, ...] = (
    "internal plumbing",
    "internal gate",
    "daemon loop",
    "heartbeat supervisor",
)

_USER_FACING_PLAIN_SUMMARIES: dict[str, str] = {
    "guide": "Inspect your project and recommend the best next workflow.",
    "init-org": "Set up Fractalpus in this repository with quick tailored choices.",
    "setup": "Configure repository settings, model presets, and safety limits.",
    "setup-keys": "Add API keys safely without exposing secrets to git or logs.",
    "status": "See project health, active work, open pull requests, and blockers in plain English.",
    "doctor": "Check that tools, models, and project configuration are healthy.",
    "quickstart": "Walk through a guided first run for this repository.",
    "plan": "Brainstorm ideas, clarify goals, or build a step-by-step roadmap.",
    "mega-plan": "Break a big multi-part goal into small, independently verifiable pull requests.",
    "research-plan": "Scout the codebase first and draft a clear, testable plan before editing.",
    "brainstorm": "Explore several different approaches before committing to one design.",
    "megaswarm": "Run independent tasks in parallel without overlapping file edits.",
    "ship": "Verify changes, open a pull request, pass checks, and merge cleanly.",
    "anti-monkey-paw": "Double-check changes for hidden shortcuts, weak tests, or unwanted side effects.",
    "ambitionmaxx": "Push for stronger, more complete solutions backed by live verification.",
    "exorcise": "Clean up outdated clutter while keeping important safety rules intact.",
    "recover-intent": "Review project history to uncover original goals and unfinished gaps.",
    "humanizer": "Turn dense technical output into clear, plain-English explanations.",
    "podcast": "Turn your repository, recent history, or a topic into an audio discussion.",
    "ghost-hands": "Automate desktop apps and browsers with built-in safety pauses.",
    "prompts": "Save reusable prompt templates and helpful session reminders.",
    "pp": "Browse, save, and reuse curated prompt templates.",
    "smartscripts": "Run fast, reusable automation scripts for routine project tasks.",
    "upgrade": "Update to the latest version and verify everything works cleanly.",
    "update": "Update your installation, repair issues, and run a health check.",
    "feedback": "Draft redacted improvement notes locally before sharing anything.",
    "fractalpus-feedback": "Gather project feedback locally into a redacted draft you can review.",
    "depot-contribute": "Prepare a reviewed SmartScript contribution for sharing.",
    "pre-pr-verify": "Run quick lint and test checks before opening a pull request.",
    "py-test": "Run the Python test suite to verify behavior.",
    "py-lint": "Run fast Python linting checks on your changes.",
    "node-test": "Run the JavaScript or TypeScript test suite.",
    "blood-check": "Check Blood source code for syntax and type errors.",
    "blood-test": "Run the Blood test suite.",
    "pulse": "Run a quick health snapshot of your project.",
    "ci-unblock": "Diagnose a failing continuous integration run and suggest a fix.",
    "issue-and-link": "Create a tracked issue and link it to the current project work.",
    "merge-closeout": "Verify and wrap up a merged pull request and its worktree.",
    "blood": "Write, test, and troubleshoot Blood code in this project.",
    "jev": "Build and tune fast classification and scoring rules.",
    "gh-board": "Track epics, sub-issues, and task status on your project board.",
    "gh-portal": "Organize and deduplicate project issues into clear work items.",
    "borax-party": "Run focused code quality reviews to eliminate filler and weak work.",
    "discover": "Scan the repository to see which tools and workflows fit best.",
    "focus": "Keep attention on the active priority.",
    "recover": "Recover from an interrupted session or stale state.",
    "reopen-ideas": "Surface previously parked ideas worth revisiting.",
    "reopen-radar": "Highlight past ideas or issues that may now be relevant.",
}

_JARGON_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\[([^\]]+)\]\(slashCommand;[^)]+\)"), r"\1"),
    (re.compile(r"\bL[0-3]\s*(?:->|→)\s*L[0-3](?:\s*(?:->|→)\s*L[0-3])*\b", re.IGNORECASE), "team"),
    (re.compile(r"\bMode\s+[A-Z]\b", re.IGNORECASE), ""),
    (re.compile(r"\bS[0-2]\s+(?:Blood|Jev|DeepSeek)\b", re.IGNORECASE), "automated"),
    (re.compile(r"\bMAST-tagged\b", re.IGNORECASE), "categorized"),
    (re.compile(r"\b\(Fractalpus\)\s*$", re.IGNORECASE), ""),
    (re.compile(r"\bsmartscript\.v\d+\b", re.IGNORECASE), "SmartScript"),
    (re.compile(r"`([^`]+)`"), r"\1"),
)

_PROFILE_BOOSTS: dict[str, dict[str, float]] = {
    "careful": {
        "guide": 16.0,
        "plan": 18.0,
        "mega-plan": 16.0,
        "research-plan": 16.0,
        "anti-monkey-paw": 18.0,
        "brainstorm": 14.0,
        "status": 12.0,
        "doctor": 12.0,
        "pre-pr-verify": 14.0,
    },
    "balanced": {
        "guide": 14.0,
        "plan": 14.0,
        "brainstorm": 14.0,
        "mega-plan": 12.0,
        "ship": 14.0,
        "status": 10.0,
        "doctor": 10.0,
        "anti-monkey-paw": 12.0,
        "pre-pr-verify": 12.0,
        "smartscripts": 10.0,
    },
    "high": {
        "megaswarm": 20.0,
        "ship": 18.0,
        "ambitionmaxx": 16.0,
        "smartscripts": 14.0,
        "pre-pr-verify": 14.0,
        "pulse": 12.0,
        "merge-closeout": 12.0,
        "ci-unblock": 12.0,
    },
    "ultra-aggro": {
        "megaswarm": 22.0,
        "ship": 20.0,
        "ambitionmaxx": 18.0,
        "smartscripts": 16.0,
        "pre-pr-verify": 14.0,
        "pulse": 12.0,
        "merge-closeout": 12.0,
        "ci-unblock": 12.0,
    },
}

_STACK_BOOSTS: dict[str, dict[str, float]] = {
    "python": {
        "py-test": 14.0,
        "py-lint": 14.0,
        "pre-pr-verify": 12.0,
        "doctor": 10.0,
        "megaswarm": 8.0,
    },
    "node_ts": {
        "node-test": 14.0,
        "pre-pr-verify": 10.0,
        "megaswarm": 8.0,
    },
    "rust": {
        "pre-pr-verify": 10.0,
        "megaswarm": 10.0,
        "anti-monkey-paw": 8.0,
    },
    "go": {
        "pre-pr-verify": 10.0,
        "megaswarm": 8.0,
    },
}

_FRESH_REPO_BOOSTS: dict[str, float] = {
    "guide": 18.0,
    "init-org": 16.0,
    "setup": 14.0,
    "quickstart": 14.0,
    "doctor": 12.0,
    "status": 10.0,
}

_COMPLEMENTARY_BOOSTS: dict[str, float] = {
    "anti-monkey-paw": 12.0,
    "ship": 12.0,
    "pre-pr-verify": 12.0,
    "brainstorm": 10.0,
    "humanizer": 8.0,
    "podcast": 6.0,
    "recover-intent": 8.0,
    "exorcise": 8.0,
    "ci-unblock": 10.0,
    "pulse": 8.0,
}

_FEATURE_TO_CAPABILITY: dict[str, tuple[str, ...]] = {
    "ghost_hands": ("ghost-hands",),
    "release_train": ("ship",),
    "auto_upgrade": ("upgrade", "update"),
}


def is_internal_plumbing(
    item_id: str,
    description: str = "",
    *,
    surface: str = "",
) -> bool:
    """Return True if a skill, SmartScript, or CLI command is internal plumbing."""
    norm_id = item_id.strip().lower().lstrip("/")
    if not norm_id:
        return True
    if norm_id in _INTERNAL_EXACT_IDS:
        return True
    if norm_id.startswith(_INTERNAL_PREFIXES):
        return True
    if norm_id.endswith(_INTERNAL_SUFFIXES):
        return True
    desc_low = description.strip().lower()
    if desc_low and any(marker in desc_low for marker in _INTERNAL_DESC_MARKERS):
        return True
    return surface == "smartscript" and norm_id.startswith("internal")


def verify_launch_command(
    command: str,
    *,
    surface: str,
    skill_names: set[str],
    smartscript_ids: set[str],
    cli_commands: set[str],
) -> bool:
    """Fail-closed verifier ensuring a launch command maps to a live registered surface."""
    cmd = command.strip()
    if not cmd:
        return False
    if surface == "skill":
        match = _SKILL_CMD_RE.match(cmd)
        if not match:
            return False
        target = match.group(1).strip().lower()
        return target in skill_names
    if surface == "smartscript":
        match = _SMARTSCRIPT_CMD_RE.match(cmd)
        if not match:
            return False
        target = match.group(1).strip().lower()
        return target in smartscript_ids
    if surface == "cli":
        match = _CLI_CMD_RE.match(cmd)
        if not match:
            return False
        target = match.group(1).strip().lower()
        return target in cli_commands
    return False


def humanize_summary(
    item_id: str,
    raw_description: str,
    *,
    surface: str,
    lang_label: str,
) -> str:
    """Return a plain-English, zero-jargon one-sentence summary for a capability."""
    norm_id = item_id.strip().lower()
    if norm_id in _USER_FACING_PLAIN_SUMMARIES:
        return _USER_FACING_PLAIN_SUMMARIES[norm_id]

    cleaned = " ".join((raw_description or "").split())
    for pattern, repl in _JARGON_REPLACEMENTS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -:")
    if cleaned:
        if len(cleaned) > 157:
            cleaned = cleaned[:154].rsplit(" ", 1)[0] + "..."
        if cleaned[-1] not in ".!?":
            cleaned += "."
        return cleaned

    pretty = norm_id.replace("-", " ").replace("_", " ")
    if surface == "smartscript":
        return f"Run the reusable {pretty} workflow for {lang_label}."
    if surface == "cli":
        return f"Run the {pretty} helper command for {lang_label}."
    return f"Launch the {pretty} workflow tailored to {lang_label}."


def _title_for(item_id: str) -> str:
    parts = [p for p in re.split(r"[-_]+", item_id.strip()) if p]
    if not parts:
        return item_id
    special = {"ci": "CI", "pr": "PR", "gh": "GitHub", "py": "Python", "cli": "CLI"}
    return " ".join(special.get(p.lower(), p.capitalize()) for p in parts)


def _normalize_invoked_set(ledger: Mapping[str, Any]) -> tuple[set[str], int]:
    """Extract normalized invoked capability tokens and total event count from a ledger summary."""
    invoked: set[str] = set()
    raw_invoked = ledger.get("invoked") or ()
    for raw in raw_invoked:
        s = str(raw).strip().lower()
        if not s:
            continue
        invoked.add(s)
        bare = s.lstrip("/")
        invoked.add(bare)
        if ":" in bare:
            invoked.add(bare.split(":", 1)[1])
        if "." in bare:
            invoked.add(bare.rsplit(".", 1)[-1])
    raw_counts = ledger.get("counts")
    if isinstance(raw_counts, Mapping):
        for raw_key, raw_val in raw_counts.items():
            try:
                if int(raw_val) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            s = str(raw_key).strip().lower()
            if not s:
                continue
            invoked.add(s)
            bare = s.lstrip("/")
            invoked.add(bare)
            if ":" in bare:
                invoked.add(bare.split(":", 1)[1])
            if "." in bare:
                invoked.add(bare.rsplit(".", 1)[-1])
    try:
        total_events = int(ledger.get("total_events") or 0)
    except (TypeError, ValueError):
        total_events = len(invoked)
    return invoked, total_events


def _load_skill_prefs_safe(
    repo_root: str | Path | None,
    skill_prefs: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Load `.ops/skill_prefs.json` safely, falling back to an empty v1.0 structure."""
    if skill_prefs is not None:
        skills_section = skill_prefs.get("skills")
        return {
            "schema_version": str(skill_prefs.get("schema_version") or "1.0"),
            "skills": dict(skills_section) if isinstance(skills_section, Mapping) else {},
        }
    if repo_root is None:
        return {"schema_version": "1.0", "skills": {}}
    try:
        prefs_path = resolve_repo_prefs_path(Path(repo_root))
        if prefs_path is None or not prefs_path.is_file():
            return {"schema_version": "1.0", "skills": {}}
        return load_prefs_file(prefs_path)
    except (OSError, ValueError, TypeError):
        return {"schema_version": "1.0", "skills": {}}


def _extract_autonomy_profile(prefs_doc: Mapping[str, Any]) -> tuple[str, set[str], set[str]]:
    """Return ``(autonomy_profile, enabled_features, onboarded_skills)`` from skill_prefs."""
    skills_map = prefs_doc.get("skills")
    if not isinstance(skills_map, Mapping):
        return "balanced", set(), set()

    onboarded: set[str] = set()
    for sname, sentry in skills_map.items():
        if isinstance(sentry, Mapping) and bool(sentry.get("onboarded")):
            onboarded.add(str(sname).strip().lower())

    init_entry = skills_map.get("init-org")
    init_cfg = init_entry.get("config") if isinstance(init_entry, Mapping) else {}
    if not isinstance(init_cfg, Mapping):
        init_cfg = {}

    profile = str(init_cfg.get("autonomy_profile") or "balanced").strip().lower()
    if profile not in _PROFILE_BOOSTS:
        profile = "balanced"

    raw_features = init_cfg.get("enabled_features") or ()
    features: set[str] = set()
    if isinstance(raw_features, Sequence) and not isinstance(raw_features, (str, bytes)):
        for feat in raw_features:
            f = str(feat).strip().lower()
            if f:
                features.add(f)
    return profile, features, onboarded


def _score_candidate(
    item_id: str,
    *,
    surface: str,
    languages: Sequence[str],
    repo_context: Mapping[str, Any],
    autonomy_profile: str,
    enabled_features: set[str],
    onboarded_skills: set[str],
    total_ledger_events: int,
    preset_names: set[str],
) -> tuple[float, str]:
    """Deterministically score a candidate and build a plain-English rank rationale."""
    norm_id = item_id.strip().lower()
    base = 20.0 if surface == "skill" else (15.0 if surface == "smartscript" else 10.0)
    score = base
    reasons: list[str] = []

    profile_map = _PROFILE_BOOSTS.get(autonomy_profile, _PROFILE_BOOSTS["balanced"])
    profile_bonus = profile_map.get(norm_id, 0.0)
    if profile_bonus > 0:
        score += profile_bonus
        reasons.append(f"fits {autonomy_profile} autonomy profile")

    for lang in languages:
        lang_bonus = _STACK_BOOSTS.get(lang, {}).get(norm_id, 0.0)
        if lang_bonus > 0:
            score += lang_bonus
            reasons.append(f"matched {lang} stack")

    if total_ledger_events == 0:
        fresh_bonus = _FRESH_REPO_BOOSTS.get(norm_id, 0.0)
        if fresh_bonus > 0:
            score += fresh_bonus
            reasons.append("high-value starter workflow")
    else:
        comp_bonus = _COMPLEMENTARY_BOOSTS.get(norm_id, 0.0)
        if comp_bonus > 0:
            score += comp_bonus
            reasons.append("complements recent activity")

    if repo_context.get("github_actions") and norm_id in {"ship", "pre-pr-verify", "ci-unblock", "anti-monkey-paw"}:
        score += 8.0
        reasons.append("matches active CI workflows")

    if not repo_context.get("has_ops_config") and norm_id in {"init-org", "setup", "quickstart"}:
        score += 10.0
        reasons.append("repo setup not yet configured")

    if repo_context.get("has_graveyard") and norm_id in {"recover-intent", "exorcise"}:
        score += 6.0
        reasons.append("useful for reviewing past lessons")

    for feat in sorted(enabled_features):
        mapped = _FEATURE_TO_CAPABILITY.get(feat, ())
        if norm_id in mapped:
            score += 9.0
            reasons.append(f"aligns with enabled {feat.replace('_', ' ')} feature")

    if norm_id in preset_names:
        score += 3.0
        reasons.append("paired with saved prompt preset")

    if norm_id in onboarded_skills:
        score += 4.0
        reasons.append("configured in your skill preferences")

    if not reasons:
        surface_label = (
            "untapped skill"
            if surface == "skill"
            else ("reusable SmartScript" if surface == "smartscript" else "CLI helper")
        )
        reasons.append(f"verified {surface_label}")

    rationale = "; ".join(reasons)
    rationale = rationale[0].upper() + rationale[1:] + "."
    return round(score, 1), rationale


def build_guide_recommendations(
    repo_context: Mapping[str, Any],
    *,
    skills: Sequence[Mapping[str, str]] = (),
    smartscripts: Sequence[str] = (),
    cli_commands: Sequence[str] = (),
    prompt_presets: Sequence[Mapping[str, str]] = (),
    ledger: Mapping[str, Any] | None = None,
    repo_root: str | Path | None = None,
    skill_prefs: Mapping[str, Any] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Dynamically score, filter, verify, and rank untapped `/guide` superpowers.

    Guarantees:
    - Excludes internal plumbing commands/packs/skills (e.g., ``bus``, ``heartbeat``, ``pcp-hook``, ``*-gate``).
    - Excludes capabilities already recorded as invoked in the ledger.
    - Fail-closed command verification: drops any entry whose ``launch_command`` is not
      verified against the live ``skills``, ``smartscripts``, or ``cli_commands`` registry.
    - Every returned entry includes ``command_verified: True``, a plain-English ``summary``,
      and a deterministic ``rank_rationale``.
    """
    ledger_map = ledger if isinstance(ledger, Mapping) else {}
    invoked, total_events = _normalize_invoked_set(ledger_map)
    languages = [str(x).strip().lower() for x in (repo_context.get("languages") or ()) if str(x).strip()]
    lang_label = ", ".join(languages) if languages else "this repository"
    preset_names = {
        str(p.get("name") or "").strip().lower()
        for p in prompt_presets
        if isinstance(p, Mapping) and str(p.get("name") or "").strip()
    }

    prefs_doc = _load_skill_prefs_safe(repo_root, skill_prefs)
    autonomy_profile, enabled_features, onboarded_skills = _extract_autonomy_profile(prefs_doc)

    skill_names = {
        str(s.get("name") or "").strip().lower()
        for s in skills
        if isinstance(s, Mapping) and str(s.get("name") or "").strip()
    }
    smartscript_ids = {str(s).strip().lower() for s in smartscripts if str(s).strip()}
    cli_command_names = {str(c).strip().lower() for c in cli_commands if str(c).strip()}

    raw_candidates: list[tuple[str, str, str, str]] = []
    seen_ids: set[str] = set()

    for s in skills:
        if not isinstance(s, Mapping):
            continue
        name = str(s.get("name") or "").strip()
        norm = name.lower()
        if not norm or norm in seen_ids:
            continue
        desc = str(s.get("description") or "").strip()
        if is_internal_plumbing(norm, desc, surface="skill"):
            continue
        seen_ids.add(norm)
        raw_candidates.append((norm, "skill", desc, f"[{name}](slashCommand;{name})"))

    for pack_id in smartscripts:
        pid = str(pack_id).strip()
        norm = pid.lower()
        if not norm or norm in seen_ids:
            continue
        if is_internal_plumbing(norm, "", surface="smartscript"):
            continue
        seen_ids.add(norm)
        raw_candidates.append((norm, "smartscript", "", f"fractalpus smartscripts run {pid}"))

    for cmd_name in cli_commands:
        cname = str(cmd_name).strip()
        norm = cname.lower()
        if not norm or norm in seen_ids:
            continue
        if is_internal_plumbing(norm, "", surface="cli"):
            continue
        seen_ids.add(norm)
        raw_candidates.append((norm, "cli", "", f"fractalpus {cname}"))

    recommendations: list[dict[str, Any]] = []
    for norm_id, surface, raw_desc, launch_command in raw_candidates:
        if norm_id in invoked or f"/{norm_id}" in invoked:
            continue
        verified = verify_launch_command(
            launch_command,
            surface=surface,
            skill_names=skill_names,
            smartscript_ids=smartscript_ids,
            cli_commands=cli_command_names,
        )
        if not verified:
            continue
        summary = humanize_summary(norm_id, raw_desc, surface=surface, lang_label=lang_label)
        score, rationale = _score_candidate(
            norm_id,
            surface=surface,
            languages=languages,
            repo_context=repo_context,
            autonomy_profile=autonomy_profile,
            enabled_features=enabled_features,
            onboarded_skills=onboarded_skills,
            total_ledger_events=total_events,
            preset_names=preset_names,
        )
        recommendations.append({
            "id": norm_id,
            "title": _title_for(norm_id),
            "surface": surface,
            "summary": summary,
            "reason": summary,
            "launch_command": launch_command,
            "command_verified": True,
            "score": score,
            "rank_rationale": rationale,
        })

    recommendations.sort(key=lambda item: (-float(item["score"]), str(item["id"])))
    if limit is not None and limit >= 0:
        return recommendations[:limit]
    return recommendations
