"""End-to-end verification tests for the Emergent Quality & Delivery Duo.

Covers:
1. ``skills/anti-monkey-paw/SKILL.md`` and ``skills/ship/SKILL.md`` contracts
   (BOM-less UTF-8, LF-only, YAML frontmatter, emergent_interview contract,
   auto-invoke slashCommand handoff triggers, zero bare ``/<cmd>`` triggers,
   and public hygiene).
2. ``smartscripts/packs/anti-monkey-paw.smartscript.json`` and
   ``smartscripts/packs/ship.smartscript.json`` (``smartscript.v2`` schema,
   acyclic ``depends_on`` DAG, auto-invoke triggers, zero invented caps,
   and live ``fractalpus.smartscripts.pack_loader`` discovery/loading).
3. Live ``@prompt:AntiMonkeyPaw`` resolution via
   ``fractalpus.prompts.presets`` and ``fractalpus.prompts.vault``.
4. Live ``fractalpus.skill_prefs.emergent_interview`` pipeline for both
   ``anti-monkey-paw`` and ``ship`` on a real temporary repository.
"""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from fractalpus.prompts.presets import get_builtin_preset
from fractalpus.prompts.vault import PromptVault
from fractalpus.skill_prefs.emergent_interview import (
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)
from fractalpus.smartscripts.pack_loader import (
    clear_pack_cache,
    discover_declarative_packs,
    load_declarative_pack,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
PACKS_DIR = REPO_ROOT / "smartscripts" / "packs"

DUO_IDS = ("anti-monkey-paw", "ship")

SLASH_COMMAND_LINK_RE = re.compile(r"\[([a-z0-9-]+)\]\(slashCommand;\1\)")
BARE_SLASH_CMD_RE = re.compile(
    r"(?<![A-Za-z0-9_./;-])/"
    r"(?:anti-monkey-paw|ship|brainstorm|mega-plan|megaswarm|ambition-max|"
    r"pcp|pp|guide|status|upgrade|fractalpus-feedback)"
    r"(?![A-Za-z0-9_.-])"
)
INVENTED_CAP_PATTERNS = ("HARD_CAP_", "MAX_WORKERS", "clamp_")
API_KEY_TOKEN_RES = (
    re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{10,}"),
)
LOCAL_PATH_FORBIDDEN = (
    "C:\\Users\\",
    "/Users/",
    "/home/",
)


def _assert_public_hygiene(text: str, path: Path) -> None:
    for pattern in API_KEY_TOKEN_RES:
        match = pattern.search(text)
        assert match is None, (
            f"{path} failed public hygiene check (API-key-shaped token: {match.group(0)!r})"
        )
    for forbidden in LOCAL_PATH_FORBIDDEN:
        assert forbidden not in text, (
            f"{path} failed public hygiene check (found local path {forbidden!r})"
        )


def _read_utf8_lf_strict(path: Path) -> str:
    assert path.is_file(), f"Missing required file: {path}"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM detected in {path}"
    assert b"\r\n" not in raw, f"CRLF line endings detected in {path}"
    return raw.decode("utf-8")


def _parse_yaml_frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter '---'"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, "SKILL.md YAML frontmatter must be closed with '---'"
    header_block = text[4:end_idx]
    parsed: dict[str, str] = {}
    for line in header_block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        parsed[key.strip()] = val.strip().strip('"').strip("'")
    return parsed


def _assert_acyclic_stages(stages: list[dict[str, Any]], pack_id: str) -> None:
    assert isinstance(stages, list) and len(stages) > 0, (
        f"Pack {pack_id!r} must define at least one stage"
    )
    stage_ids: list[str] = []
    for stage in stages:
        sid = stage.get("id")
        assert isinstance(sid, str) and sid.strip(), (
            f"Every stage in {pack_id!r} must have a non-empty string 'id'"
        )
        stage_ids.append(sid)

    id_set = set(stage_ids)
    assert len(id_set) == len(stage_ids), f"Duplicate stage IDs in {pack_id!r}"

    indegree: dict[str, int] = {sid: 0 for sid in stage_ids}
    dependents: dict[str, list[str]] = {sid: [] for sid in stage_ids}
    for stage in stages:
        sid = stage["id"]
        deps = stage.get("depends_on", [])
        assert isinstance(deps, list), f"Stage {sid!r} depends_on must be a list"
        for dep in deps:
            assert dep in id_set, (
                f"Stage {sid!r} in {pack_id!r} depends on unknown stage {dep!r}"
            )
            dependents[dep].append(sid)
            indegree[sid] += 1

    queue: deque[str] = deque(sid for sid, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    assert visited == len(stage_ids), f"Cycle detected in depends_on DAG for {pack_id!r}"


def _extract_trigger_strings(triggers: Any) -> list[str]:
    result: list[str] = []
    if isinstance(triggers, list):
        for item in triggers:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                for key in ("command", "trigger", "invoke", "markdown", "label"):
                    val = item.get(key)
                    if isinstance(val, str) and "slashCommand;" in val:
                        result.append(val)
    elif isinstance(triggers, dict):
        for val in triggers.values():
            result.extend(_extract_trigger_strings(val))
    return result


# ---------------------------------------------------------------------------
# 1. SKILL.md contract tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", DUO_IDS)
def test_duo_skill_md_encoding_frontmatter_and_contract(skill_id: str) -> None:
    skill_path = SKILLS_DIR / skill_id / "SKILL.md"
    text = _read_utf8_lf_strict(skill_path)

    frontmatter = _parse_yaml_frontmatter(text)
    assert frontmatter.get("name"), f"{skill_path} frontmatter missing 'name'"
    assert frontmatter.get("description"), f"{skill_path} frontmatter missing 'description'"

    assert "emergent_interview" in text, (
        f"{skill_path} must reference the emergent_interview contract"
    )
    assert "static menu" in text.lower() or "zero static" in text.lower(), (
        f"{skill_path} must explicitly enforce zero static menus"
    )

    slash_links = SLASH_COMMAND_LINK_RE.findall(text)
    assert len(slash_links) >= 1, (
        f"{skill_path} must include auto-invoke [<cmd>](slashCommand;<cmd>) triggers"
    )

    bare_matches = BARE_SLASH_CMD_RE.findall(text)
    assert not bare_matches, (
        f"{skill_path} contains bare slash-command triggers: {bare_matches}"
    )

    _assert_public_hygiene(text, skill_path)


def test_anti_monkey_paw_both_blades_contract() -> None:
    """Assert BOTH blades of the Code Monkey's Paw in SKILL.md and smartscript.v2 pack."""
    skill_text = _read_utf8_lf_strict(SKILLS_DIR / "anti-monkey-paw" / "SKILL.md").lower()
    pack_text = _read_utf8_lf_strict(
        PACKS_DIR / "anti-monkey-paw.smartscript.json"
    ).lower()

    for label, text in (
        ("skills/anti-monkey-paw/SKILL.md", skill_text),
        ("smartscripts/packs/anti-monkey-paw.smartscript.json", pack_text),
    ):
        assert "blade 1" in text and "hollow compliance" in text, (
            f"{label} must explicitly audit Blade 1 (Hollow Compliance)"
        )
        assert "blade 2" in text and (
            "second-order" in text or "unintended" in text
        ), (
            f"{label} must explicitly audit Blade 2 (Unintended & Unforeseen "
            "Second-Order Consequences)"
        )
        assert "genie" in text, (
            f"{label} must include adversarial genie red-teaming for Blade 2"
        )


# ---------------------------------------------------------------------------
# 2. smartscript.v2 pack tests + live pack_loader verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pack_id", DUO_IDS)
def test_duo_smartscript_pack_structure_dag_and_hygiene(pack_id: str) -> None:
    pack_path = PACKS_DIR / f"{pack_id}.smartscript.json"
    text = _read_utf8_lf_strict(pack_path)
    data = json.loads(text)

    assert isinstance(data, dict)
    assert data.get("schema") == "smartscript.v2"
    assert data.get("id") == pack_id
    assert isinstance(data.get("name"), str) and data["name"].strip()

    _assert_acyclic_stages(data.get("stages", []), pack_id)

    triggers = data.get("next_step_triggers")
    assert triggers, f"{pack_path} must define non-empty next_step_triggers"
    trigger_strings = _extract_trigger_strings(triggers)
    assert trigger_strings, (
        f"{pack_path} next_step_triggers must contain [<cmd>](slashCommand;<cmd>) entries"
    )
    for trigger_str in trigger_strings:
        assert SLASH_COMMAND_LINK_RE.search(trigger_str), (
            f"Invalid trigger format in {pack_path}: {trigger_str!r}"
        )

    bare_matches = BARE_SLASH_CMD_RE.findall(text)
    assert not bare_matches, (
        f"{pack_path} contains bare slash-command triggers: {bare_matches}"
    )

    for cap_token in INVENTED_CAP_PATTERNS:
        assert cap_token not in text, (
            f"{pack_path} must not contain invented cap token {cap_token!r}"
        )

    _assert_public_hygiene(text, pack_path)


def test_live_pack_loader_discovers_and_loads_duo() -> None:
    clear_pack_cache()
    discovered = discover_declarative_packs()
    for pack_id in DUO_IDS:
        assert pack_id in discovered, (
            f"discover_declarative_packs() did not find {pack_id!r}"
        )
        assert discovered[pack_id].is_file()

        loaded = load_declarative_pack(pack_id)
        assert loaded["schema"] == "smartscript.v2"
        assert loaded["id"] == pack_id
        assert len(loaded["stages"]) > 0


# ---------------------------------------------------------------------------
# 3. Live @prompt:AntiMonkeyPaw resolution
# ---------------------------------------------------------------------------


def test_live_anti_monkey_paw_preset_and_vault_resolution(tmp_path: Path) -> None:
    preset = get_builtin_preset("AntiMonkeyPaw")
    assert preset is not None
    assert preset.name == "AntiMonkeyPaw"
    assert preset.summary.strip()
    assert "No mock tautologies" in preset.content

    vault = PromptVault(
        repo_root=tmp_path,
        global_dir=tmp_path / "global_prompts",
    )
    entry = vault.get("AntiMonkeyPaw")
    assert entry is not None
    assert entry.name == "AntiMonkeyPaw"
    assert entry.scope == "builtin"
    assert entry.tokens > 0

    resolution = vault.resolve_text("Enforce @prompt:AntiMonkeyPaw before merge.")
    assert not resolution.missing
    assert resolution.total_tokens > 0
    assert any(item.name == "AntiMonkeyPaw" for item in resolution.resolved)
    assert "AntiMonkeyPaw" in resolution.receipt
    assert "@prompt:AntiMonkeyPaw" not in resolution.expanded_text
    assert "No mock tautologies" in resolution.expanded_text


# ---------------------------------------------------------------------------
# 4. Live emergent_interview pipeline for both skills
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", DUO_IDS)
def test_live_emergent_interview_pipeline_for_duo(
    tmp_path: Path, skill_id: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-repo"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "SCARS.md").write_text(
        "## Scar 1: Silent regression\nDetails.\n",
        encoding="utf-8",
    )

    context = inspect_project_context(tmp_path)
    assert context.repo_name == tmp_path.name
    assert "Python" in context.languages
    assert context.fractalpus_version == "1.2.3"
    assert context.scar_count >= 1

    plan = generate_emergent_interview(skill_id, context)
    assert plan.skill_name == skill_id
    assert len(plan.rounds) >= 1

    payload = render_ask_question_payload(plan.rounds[0])
    assert len(payload) >= 3
    for item in payload:
        assert isinstance(item["question"], str) and item["question"].strip()
        assert isinstance(item["options"], list) and len(item["options"]) >= 2
        assert isinstance(item["is_multi_select"], bool)

    answers = {
        "depth": "deep — Full diagnostic & multi-pass synthesis",
        "gearing": "swarm — Parallel specialist lanes",
        "focus_areas": [
            "quality_gates — Tests, lints, and safety checks",
            "scars_and_friction — Recent scars",
        ],
    }
    followup_plan = generate_emergent_interview(
        skill_id, context, prior_answers=answers
    )
    assert len(followup_plan.rounds) >= 2

    spec = build_parameterized_execution_spec(skill_id, context, answers)
    assert spec["skill_name"] == skill_id
    assert spec["depth"] == "deep"
    assert spec["gearing"] == "swarm"
    assert "quality_gates" in spec["focus_areas"]
    assert spec["context_summary"]["repo_name"] == tmp_path.name
    assert json.loads(json.dumps(spec))["skill_name"] == skill_id
