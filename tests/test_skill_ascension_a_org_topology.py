"""Behavioral & contract verification tests for SKILL-A (#3099):
Holistic Fractalpus-Native Upgrade of Org, Topology & Shift Skills (8 skills).
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNED_SKILLS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "chief-of-staff",
    "ops-delegate",
    "pcp",
    "shift-handoff",
)

# Valid subcommands under `fractalpus bus` verified from fractalpus/bus/*.py + org_bus.py
_KNOWN_EXTRA_TOP_LEVEL_CLI: frozenset[str] = frozenset(
    {
        "train",
    }
)


def _skill_path(skill: str) -> Path:
    return REPO_ROOT / "skills" / skill / "SKILL.md"


def _read_skill(skill: str) -> str:
    return _skill_path(skill).read_text(encoding="utf-8")


def _load_config() -> dict:
    return json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", text, re.DOTALL)
    assert match is not None, "SKILL.md must begin with valid YAML frontmatter delimited by ---"
    raw_yaml, body = match.group(1), match.group(2)
    meta: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    for line in raw_yaml.splitlines():
        key_match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if key_match and not line.startswith(" "):
            if current_key is not None:
                meta[current_key] = " ".join(buf).strip()
            current_key = key_match.group(1)
            val = key_match.group(2).strip()
            buf = [] if val in (">-", ">", "|", "|-") else [val]
        elif current_key is not None and line.strip():
            buf.append(line.strip())
    if current_key is not None:
        meta[current_key] = " ".join(buf).strip()
    return meta, body


def _load_sync_living_docs() -> ModuleType:
    path = REPO_ROOT / "scripts" / "sync_living_docs.py"
    spec = importlib.util.spec_from_file_location("sync_living_docs_skill_a", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sync_living_docs_skill_a"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. YAML Frontmatter & Hygiene Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill", OWNED_SKILLS)
def test_frontmatter_and_public_hygiene(skill: str) -> None:
    text = _read_skill(skill)
    meta, body = _parse_frontmatter(text)
    assert meta.get("name") == skill
    assert len(meta.get("description", "")) >= 20
    assert len(body.strip()) >= 400

    # Zero machine-local paths or leaked user directories
    assert not re.search(r"[A-Za-z]:\\Users\\|/Users/|/home/", text), (
        f"{skill}: machine-local home path leaked"
    )
    assert "D:\\Fractalpus" not in text and "D:/Fractalpus" not in text

    # Zero stale Carbon model recommendations (Carbon is banned from shipped defaults)
    assert not re.search(r"gemini-(?:4-)?carbon", text, re.IGNORECASE), (
        f"{skill}: stale Carbon model slug found"
    )

    # Zero hosted-Jev honesty violations
    assert not re.search(r"\blocal\s+jev\b", text, re.IGNORECASE)
    assert not re.search(r"\$0(?:\.00)?\s+jev\b", text, re.IGNORECASE)
    assert not re.search(r"\bjev\b[^\n]{0,40}\bin-process\b", text, re.IGNORECASE)

    # Zero invented caps / stale ceilings / polling dogma / hardcoded PCP matrix counts
    assert "HARD_CAP_" not in text
    assert not re.search(r"sniper_max_files\s*[:=]\s*10\b", text)
    assert "160/280" not in text
    assert "bus watch --interval" not in text
    assert not re.search(r"\b5\s*[x×]\s*(?:10|16)\b", text)


# ---------------------------------------------------------------------------
# 2. Helium-First Lean Gearing & Zero-Carbon Shipped Defaults (SSOT Config)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill", ("l0", "l1", "l2", "l3", "chief-of-staff", "ops-delegate", "pcp", "shift-handoff"))
def test_rev80_helium_first_gearing(skill: str) -> None:
    cfg = _load_config()
    models = cfg["models"]
    # SSOT contract: zero Carbon in shipped defaults across all gears
    for gear_name, gear in cfg["gears"].items():
        for tier, slugs in gear["models"].items():
            for slug in slugs:
                assert "carbon" not in slug.lower(), f"Carbon leaked into {gear_name}.{tier}: {slug}"
    assert "helium" in models["worker"].lower()
    assert "helium" in models["l2"].lower()
    assert "helium" in models["l1"].lower()

    text = _read_skill(skill)
    assert "fractalpus.config.json" in text or "gears" in text.lower() or "model" in text.lower()


# ---------------------------------------------------------------------------
# 3. Cross-Organism Composition Contracts ("Everything Knows Everything Else")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill", OWNED_SKILLS)
def test_cross_organism_core_pillars(skill: str) -> None:
    text = _read_skill(skill)

    # Push-First Comms v2 (reactive push, zero polling)
    assert "send_message" in text or "bus send" in text
    assert "polling" in text.lower()

    # SmartScripts / Auto-Composer wiring
    assert "smartscripts" in text.lower() or "smartscript" in text.lower()

    # 4-System Yin-Yang awareness (Blood S0 + hosted Jev S1 + OpenRouter S2)
    assert "Blood S0" in text
    assert "jev-1.16.0" in text
    assert "OpenRouter" in text

    # Pre-compaction shift rotation awareness (SSOT: fractalpus.config.json shift_budgets)
    cfg = _load_config()
    shift_budgets = cfg["shift_budgets"]
    assert 0 < shift_budgets["yellow_context_pct"] < shift_budgets["red_context_pct"] < 1.0
    assert shift_budgets["pcp_rotation_compactions"] >= 1
    assert "ShiftCapsuleV1" in text
    assert "shift_budgets" in text or "fractalpus.config.json" in text or "shift rotation" in text.lower()

    # Autonomic Brain (Zero Babysitting)
    assert "reopen_radar" in text
    assert "blind-witness" in text.lower()
    assert "slash command" in text.lower() or "slash-command" in text.lower()


@pytest.mark.parametrize("skill", ("l0", "l1", "l2", "l3", "chief-of-staff", "pcp", "shift-handoff"))
def test_live_active_bai_and_zero_shadow_eval(skill: str) -> None:
    text = _read_skill(skill)
    assert "BAI" in text
    assert "ACTIVE" in text
    assert "zero `SHADOW_EVAL`" in text or "Zero `SHADOW_EVAL`" in text or "dead `SHADOW_EVAL`" in text


@pytest.mark.parametrize("skill", ("l0", "l1", "l2", "l3", "chief-of-staff", "ops-delegate", "pcp"))
def test_deliverable_qa_gate_and_bucket_a_rails(skill: str) -> None:
    text = _read_skill(skill)
    assert "DeliverableQAGate" in text
    assert "Bucket-A" in text or "git worktree remove" in text


# ---------------------------------------------------------------------------
# 4. Real Live CLI Parity (No Hallucinated `fractalpus <cmd>` Invocations)
# ---------------------------------------------------------------------------


def _discover_live_cli_commands() -> set[str]:
    """Discover real registered top-level `fractalpus` commands via runtime registry + AST."""
    sync_mod = _load_sync_living_docs()
    commands = set(sync_mod.discover_top_level_cli_commands(REPO_ROOT)) | set(
        _KNOWN_EXTRA_TOP_LEVEL_CLI
    )
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from fractalpus.commands import discover_commands

    discovered = discover_commands()
    if isinstance(discovered, dict):
        commands.update(str(name) for name in discovered.keys())
    else:
        for spec in discovered:
            commands.add(str(getattr(spec, "name", spec)))
    return commands


def test_referenced_fractalpus_cli_commands_exist_in_repo() -> None:
    live_commands = _discover_live_cli_commands()
    assert live_commands, "Failed to discover live top-level CLI commands"

    cmd_re = re.compile(r"`fractalpus\s+([a-z][a-z0-9-]*)")
    code_cmd_re = re.compile(r"(?m)^\s*fractalpus\s+([a-z][a-z0-9-]*)")

    missing: list[tuple[str, str]] = []
    for skill in OWNED_SKILLS:
        text = _read_skill(skill)
        referenced = set(cmd_re.findall(text)) | set(code_cmd_re.findall(text))
        assert referenced, f"{skill}: expected at least one real `fractalpus` command reference"
        for cmd in sorted(referenced):
            if cmd not in live_commands:
                missing.append((skill, cmd))

    assert not missing, f"Skills reference nonexistent top-level CLI commands: {missing}"


# ---------------------------------------------------------------------------
# 5. Skill-Specific Behavioral & Architectural Contracts
# ---------------------------------------------------------------------------


def test_l0_three_substrate_and_rolling_watermark_contract() -> None:
    text = _read_skill("l0")
    for required in (
        "bus launch --manifest",
        "launch-sniper",
        "astra-pool",
        "gpt-6.3-astra",
        "SquadProcess",
        "HyperSquadRunner",
        "Rolling Watermark",
        "smartscript.v2",
        "pcp/roles/*.md",
        "E+ A- C+ N- O+",
        "/recover-intent",
        "/exorcise",
        "/research-plan",
        "DeliverableQAReceiptV1",
        "upgrade --local-main",
        "Standing Human Authority",
        "fractalpus hands",
        "shift_budgets",
        "/goal",
    ):
        assert required in text, f"l0/SKILL.md missing required capability: {required}"


def test_l1_domain_orchestration_and_perturbation_contract() -> None:
    text = _read_skill("l1")
    for required in (
        "architect cones",
        "wave_compile",
        "octopus_census",
        "epistemic_tablets",
        "astra_sniper",
        "chief_of_staff",
        "smartscript.v2",
        "SS-09..SS-11",
        "TDD_THEATER",
        "E+ A- C+ N- O+",
        "bus launch --manifest",
        "DeliverableQAReceiptV1",
        "DecisionEffectV1",
    ):
        assert required in text, f"l1/SKILL.md missing required capability: {required}"


def test_l2_chemistry_tablets_and_shift_left_astra_contract() -> None:
    text = _read_skill("l2")
    for required in (
        "architect cones",
        "launch-sniper",
        "CONTRACT_SAFE_LEAF_BUILDER",
        "E+ A- C+ N- O+",
        "C5 Arrival Tablets",
        "cone memory",
        "smartscript.v2",
        "Rev 60",
        "max_passes_per_pr: 1",
        "DeliverableQAReceiptV1",
        "DecisionEffectV1",
        "behavioral_delta",
        "l3_subagents_count >= 1",
    ):
        assert required in text, f"l2/SKILL.md missing required capability: {required}"


def test_l3_deepest_tier_swarm_and_anti_cement_contract() -> None:
    text = _read_skill("l3")
    for required in (
        "Hard `L4+` Ceiling",
        'swarm{action:"add"',
        "l3_subagents_count >= 1",
        "E+ A- C+ N- O+",
        "enforce_contract_safety_regime",
        "fractalpus hands",
        "TDD_THEATER",
        "cement",
        "DeliverableQAReceiptV1",
        "DecisionEffectV1",
        "RoleOutcomeEventV1",
    ):
        assert required in text, f"l3/SKILL.md missing required capability: {required}"


def test_cos_and_ops_delegate_sharded_pool_and_close_wave_contract() -> None:
    for skill in ("chief-of-staff", "ops-delegate"):
        text = _read_skill(skill)
        for required in (
            "@cos-1..@cos-N",
            "ship-sharded",
            "fractalpus ship",
            "train run",
            "gh-portal",
            "fractalpus board",
            "upgrade --local-main --json",
            "MCP",
            "bus close-wave",
            "RoleOutcomeEventV1",
            "BAI",
        ):
            assert required in text, f"{skill}/SKILL.md missing required capability: {required}"


def test_pcp_dynamic_roles_chemistry_and_hydration_contract() -> None:
    text = _read_skill("pcp")
    for required in (
        "pcp/roles/*.md",
        "showrunner",
        "taste_critic",
        "bounty_hunter",
        "ghost_hands_operator",
        "formal_prover",
        "oss_diplomat",
        "E+ A- C+ N- O+",
        "enforce_contract_safety_regime",
        "AdaptiveBAIRacingEliminator",
        "400-character guillotines",
        "C5 Arrival Tablets",
        "Bi-Temporal Cone Memory",
        "ShiftCapsuleV1",
        "shift_budgets",
    ):
        assert required in text, f"pcp/SKILL.md missing required capability: {required}"


def test_shift_handoff_pre_compaction_and_live_rebind_contract() -> None:
    cfg = _load_config()
    shift_budgets = cfg["shift_budgets"]
    assert 0 < shift_budgets["yellow_context_pct"] < shift_budgets["red_context_pct"] < 1.0
    assert 0 < shift_budgets["yellow_transcript_mb"] < shift_budgets["red_transcript_mb"]
    assert shift_budgets["pcp_rotation_compactions"] >= 1

    text = _read_skill("shift-handoff")
    for required in (
        "shift_budgets",
        "/goal",
        "ShiftCapsuleV1",
        "bus rebind",
        "bus directory",
        "non-recursively",
        "RoleOutcomeEventV1",
        "bus close-wave",
    ):
        assert required in text, f"shift-handoff/SKILL.md missing required capability: {required}"
