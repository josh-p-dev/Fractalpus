"""Behavioral & contract verification tests for Skill Ascension Lane B (8 Intelligence/Research/Verification skills).

Verifies:
1. Exact YAML frontmatter integrity (`name`, `description`) across all 8 owned skills.
2. Live CLI command parity: every ``fractalpus <cmd>`` invocation cited in fenced
   shell blocks resolves to a real registered command in the live CLI surface.
3. Zero dishonest Jev claims, secret leaks, or machine-local path leaks via the live
   ``scripts/check_public_hygiene.py`` scanner.
4. Zero shadow-mode purgatory defaults, invented concurrency/budget cap endorsements,
   or offline-cosplay regressions.
5. Holistic cross-organism composition contracts (4-System Yin-Yang stack, SS-09..SS-11
   3-outcome gates, Rev-62 Pillar-4 unrealized-organ protection, Rev-60 1-pass cap,
   Bucket-A safety/privacy rails, and Auto-Scar immune compilation).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import sys
from types import ModuleType
import pytest

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.commands.domain_router import get_all_cli_commands
from fractalpus.routing_economy import JEV_HOSTED_MODEL_ID

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
HYGIENE_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

OWNED_SKILLS: tuple[str, ...] = (
    "research-plan",
    "exorcise",
    "rsi-loop",
    "borax-party",
    "smartscripts",
    "jev",
    "peer-reviewer",
    "astra-sniper",
)

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)
_CODE_BLOCK_RE = re.compile(r"```(?:bash|sh|shell)?\r?\n(.*?)```", re.DOTALL)
_FRACTALPUS_CMD_RE = re.compile(r"(?m)^\s*(?:[^#\n]*\|\s*)?fractalpus\s+([a-z][a-z0-9-]*)")


def _load_script_module(name: str, path: Path) -> ModuleType:
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


def _read_skill(skill_name: str) -> str:
    path = SKILLS_DIR / skill_name / "SKILL.md"
    assert path.is_file(), f"Missing skill file: {path}"
    return path.read_text(encoding="utf-8")


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, "SKILL.md must begin with valid YAML frontmatter delimited by ---"
    fm_block = match.group(1)
    parsed: dict[str, str] = {}
    current_key: str | None = None
    for line in fm_block.splitlines():
        if re.match(r"^[a-zA-Z0-9_-]+\s*:", line):
            key, _, val = line.partition(":")
            current_key = key.strip()
            parsed[current_key] = val.strip()
        elif current_key is not None and line.startswith((" ", "\t")):
            parsed[current_key] = (parsed[current_key] + " " + line.strip()).strip()
    return parsed


def _registered_cli_verbs() -> set[str]:
    verbs: set[str] = set()
    for entry in get_all_cli_commands():
        name = str(entry.get("name", "")).strip()
        if name:
            verbs.add(name)
        for alias in entry.get("aliases") or ():
            a = str(alias).strip()
            if a:
                verbs.add(a)
    return verbs


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_frontmatter_and_structure_integrity(skill_name: str) -> None:
    text = _read_skill(skill_name)
    fm = _parse_frontmatter(text)
    assert fm.get("name") == skill_name
    desc = fm.get("description", "").strip().strip('"').strip("'")
    assert len(desc) >= 30, f"{skill_name} description unexpectedly empty or truncated"
    # No stale v3.x version cement pins
    assert "v3.9.0" not in text
    assert "v3.8.0" not in text


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_cited_cli_commands_exist_in_live_registry(skill_name: str) -> None:
    text = _read_skill(skill_name)
    registered = _registered_cli_verbs()
    found_cmds: set[str] = set()
    for block in _CODE_BLOCK_RE.findall(text):
        for cmd in _FRACTALPUS_CMD_RE.findall(block):
            found_cmds.add(cmd)
    missing = sorted(cmd for cmd in found_cmds if cmd not in registered)
    assert not missing, f"{skill_name} cites unregistered fractalpus CLI command(s): {missing}"


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_hygiene_and_jev_honesty_clean(skill_name: str) -> None:
    hygiene = _load_script_module("check_public_hygiene", HYGIENE_PATH)
    path = SKILLS_DIR / skill_name / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    rel_path = f"skills/{skill_name}/SKILL.md"

    jev_violations = hygiene.scan_jev_honesty_text(rel_path, text)
    assert not jev_violations, f"Jev honesty violation(s) in {rel_path}: {jev_violations}"

    # Verify zero hardcoded personal/machine paths or raw credentials
    assert "C:\\Users\\" not in text and "C:/Users/" not in text
    assert "sk-or-v1-" not in text
    assert "ghp_" not in text


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_rev82_autonomic_brain_zero_babysitting_embedded(skill_name: str) -> None:
    text = _read_skill(skill_name)
    assert "Rev 82" in text, f"{skill_name} missing Rev 82 Autonomic Brain contract"
    assert "Zero Babysitting" in text, f"{skill_name} missing Zero Babysitting directive"
    assert "Blood S0" in text, f"{skill_name} missing Blood S0 autonomic trigger layer"
    assert JEV_HOSTED_MODEL_ID in text, f"{skill_name} missing hosted {JEV_HOSTED_MODEL_ID} S1 layer"
    assert ":floor" in text, f"{skill_name} missing DeepSeek :floor S2 layer"


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_no_shadow_mode_or_invented_cap_endorsements(skill_name: str) -> None:
    text = _read_skill(skill_name)
    # Must never instruct callers to enable shadow mode or artificial budget/tab caps
    assert "--shadow-mode" not in text
    assert "shadow_mode: true" not in text.lower()
    assert "peer_sniper_enabled: false` default" not in text
    assert "max_tabs=1`" not in text or any(
        neg in line.lower()
        for line in text.splitlines()
        if "max_tabs=1" in line
        for neg in ("ban", "forbidden", "unjustified", "invented", "spoon", "target")
    )


def test_research_plan_holistic_contracts() -> None:
    text = _read_skill("research-plan")
    assert "/recover-intent" in text
    assert "fractalpus voi-plan" in text
    assert "fractalpus architect cones" in text
    assert "E+ A- C+ N- O+" in text
    assert "a_1 -> a_2" in text
    assert "fractalpus.research_swarm" in text
    assert "fractalpus hands browse" in text
    assert "fractalpus perturbation audit" in text
    assert "fractalpus deliverable-qa verify" in text
    assert "TDD_THEATER" in text
    assert "unit_verified != live_verified" in text
    assert ".ops/captures/" in text


def test_exorcise_holistic_contracts() -> None:
    text = _read_skill("exorcise")
    assert "/recover-intent" in text
    assert "fractalpus architect scan" in text
    assert "fractalpus architect cones" in text
    assert "fractalpus octopus-census" in text
    assert "fractalpus.anti_sandbag_auditor" in text
    assert "UNCORK-03" in text
    assert "Rev-62 Pillar-4" in text
    assert "invoked == 0" in text
    assert "Bucket A" in text
    assert "fractalpus astra-pool run" in text
    assert "fractalpus bus launch --manifest" in text


def test_rsi_loop_holistic_contracts() -> None:
    text = _read_skill("rsi-loop")
    assert "attempted -> executed -> delivered -> consumed -> outcome_verified" in text
    assert "SHADOW_EVAL" in text and "abolished" in text
    assert "ACTIVE" in text and "BAI" in text
    assert "SS-09..SS-11" in text
    assert "fractalpus perturbation audit" in text
    assert "fractalpus crystallize" in text
    assert "fractalpus compose portal" in text
    assert "fractalpus upgrade --local-main" in text
    assert "Reason + Expiry" in text
    assert "fractalpus verify-falsify --compile-graveyard" in text


def test_borax_party_holistic_contracts() -> None:
    text = _read_skill("borax-party")
    assert "fractalpus.anti_sandbag_auditor" in text
    assert "UNCORK-03" in text
    assert "offline_structural_fallback_degraded" in text
    assert "E+ A- C+ N- O+" in text
    assert "unit_verified != live_verified" in text
    assert "TDD_THEATER" in text
    assert "Rev-62 Pillar-4" in text
    assert "invoked == 0" in text
    assert "fractalpus octopus-census" in text
    assert "fractalpus deliverable-qa verify" in text


def test_smartscripts_holistic_contracts() -> None:
    text = _read_skill("smartscripts")
    assert "smartscript.v2" in text
    assert "Smartscript-Depot v0.2.1+" in text
    assert "Cerebellum" in text and "fractalpus/cerebellum/" in text
    assert "shadow_canary" in text or "Shadow-Canary" in text
    assert "SS-09..SS-11" in text
    assert f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor" in text
    assert 'provider.sort="price"' in text
    assert "act" in text and "escalate" in text and "hold" in text
    assert "hunt" in text and "consent" in text and "compose" in text
    assert "--confirm-public-pr" in text
    assert "N-1 rollback" in text
    assert "SelfHealer" in text
    assert "HyperSquadRunner" in text
    assert "DeliverableQAGate" in text
    assert "browse_swarm" in text
    assert "visual_qa" in text
    assert "fractalpus do" in text
    assert "fractalpus jev-craft" in text
    assert "fractalpus smartscripts hunt" in text
    assert "fractalpus smartscripts consent" in text
    assert "fractalpus smartscripts compose" in text
    assert "fractalpus smartscripts promote" in text
    assert "fractalpus smartscripts rollback" in text
    assert "fractalpus crystallize" in text
    assert "fractalpus compose portal" in text


def test_jev_holistic_contracts() -> None:
    text = _read_skill("jev")
    assert JEV_HOSTED_MODEL_ID in text
    for prim in ("noul", "choice", "score", "box"):
        assert f"`{prim}`" in text
    assert "criteria" in text
    assert "decision.answer" in text
    assert "act" in text and "escalate" in text and "hold" in text
    assert "SS-09" in text and "SS-10" in text and "SS-11" in text
    assert ".ops/jev_receipts.jsonl" in text
    assert "validate_capture_provenance" in text
    assert "fractalpus jev-craft" in text
    assert "fractalpus perturbation audit" in text


def test_peer_reviewer_and_astra_sniper_holistic_contracts() -> None:
    peer_text = _read_skill("peer-reviewer")
    assert "scripts/config_loader.py" in peer_text
    assert "peer_reviewers" in peer_text

    astra_text = _read_skill("astra-sniper")
    assert "models.peer_sniper" in astra_text

    for text in (peer_text, astra_text):
        assert "Rev-60" in text
        assert "E+ A- C+ N- O+" in text
        assert "SS-09..SS-11" in text
        assert "fractalpus astra-pool" in text
        assert "fractalpus verify-falsify --compile-graveyard" in text
        assert "Bucket-A" in text
        assert "scar-1b7282b02121" in text
