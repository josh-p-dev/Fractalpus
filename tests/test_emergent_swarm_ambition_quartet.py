"""Behavioral tests for the emergent swarm & ambition quartet skills and SmartScript packs."""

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
    discover_declarative_packs,
    load_declarative_pack,
    load_verified_declarative_pack,
    seal_pack_manifest,
    verify_pack_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
PACKS_DIR = REPO_ROOT / "smartscripts" / "packs"

QUARTET_SKILLS: tuple[str, ...] = (
    "brainstorm",
    "mega-plan",
    "megaswarm",
    "ambitionmaxx",
)

REQUIRED_HANDOFFS: dict[str, tuple[str, ...]] = {
    "brainstorm": (
        "[mega-plan](slashCommand;mega-plan)",
        "[megaswarm](slashCommand;megaswarm)",
        "[ambitionmaxx](slashCommand;ambitionmaxx)",
    ),
    "mega-plan": (
        "[megaswarm](slashCommand;megaswarm)",
        "[anti-monkey-paw](slashCommand;anti-monkey-paw)",
        "[ship](slashCommand;ship)",
    ),
    "megaswarm": (
        "[anti-monkey-paw](slashCommand;anti-monkey-paw)",
        "[ship](slashCommand;ship)",
        "[ambitionmaxx](slashCommand;ambitionmaxx)",
    ),
    "ambitionmaxx": (
        "[brainstorm](slashCommand;brainstorm)",
        "[megaswarm](slashCommand;megaswarm)",
        "[anti-monkey-paw](slashCommand;anti-monkey-paw)",
        "[pcp](slashCommand;pcp)",
    ),
}

BARE_SLASH_CMD_RE = re.compile(
    r"(?<![\w;/])/(?:brainstorm|mega-plan|megaswarm|ambitionmaxx|ship"
    r"|anti-monkey-paw|pcp|pp|guide|fractalpus-feedback)\b"
)
SLASH_COMMAND_LINK_RE = re.compile(r"\[[^\]]+\]\(slashCommand;[a-z0-9-]+\)")
FORBIDDEN_CAP_TOKENS: tuple[str, ...] = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS")
FORBIDDEN_SECRET_PREFIXES: tuple[str, ...] = ("sk" + "-", "ghp" + "_", "AI" + "za")
FORBIDDEN_HOME_PATHS: tuple[str, ...] = ("C:\\Users\\", "/Users/")


def _parse_yaml_frontmatter(text: str) -> dict[str, str]:
    """Parse simple key: value YAML frontmatter from a SKILL.md document."""
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter '---\\n'"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, "SKILL.md YAML frontmatter must close with '\\n---\\n'"
    block = text[4:end_idx]
    parsed: dict[str, str] = {}
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        parsed[key.strip()] = val.strip().strip('"').strip("'")
    return parsed


def _assert_acyclic_dag(stages: list[dict[str, Any]]) -> list[str]:
    """Validate stage dependency references and return a topological ordering."""
    assert stages, "stages must be non-empty"
    stage_ids: list[str] = []
    for stage in stages:
        stage_id = stage.get("id")
        assert isinstance(stage_id, str) and stage_id.strip(), f"Invalid stage id: {stage!r}"
        stage_ids.append(stage_id)

    stage_set = set(stage_ids)
    assert len(stage_set) == len(stage_ids), f"Duplicate stage ids found: {stage_ids}"

    in_degree: dict[str, int] = {sid: 0 for sid in stage_ids}
    dependents: dict[str, list[str]] = {sid: [] for sid in stage_ids}

    for stage in stages:
        sid = stage["id"]
        deps = stage.get("depends_on", [])
        assert isinstance(deps, list), f"depends_on must be a list for stage {sid!r}"
        for dep in deps:
            assert dep in stage_set, f"Stage {sid!r} depends_on unknown stage {dep!r}"
            assert dep != sid, f"Stage {sid!r} cannot depend on itself"
            dependents[dep].append(sid)
            in_degree[sid] += 1

    queue: deque[str] = deque(sid for sid in stage_ids if in_degree[sid] == 0)
    topo_order: list[str] = []
    while queue:
        current = queue.popleft()
        topo_order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    assert len(topo_order) == len(stage_ids), "Cycle detected in SmartScript stage DAG"
    return topo_order


def _extract_next_step_triggers(manifest: dict[str, Any]) -> list[str]:
    """Extract trigger strings from manifest next_steps entries."""
    next_steps = manifest.get("next_steps")
    assert isinstance(next_steps, list) and next_steps, "Manifest must define non-empty next_steps"
    triggers: list[str] = []
    for entry in next_steps:
        if isinstance(entry, str):
            triggers.append(entry)
        elif isinstance(entry, dict):
            trigger = entry.get("trigger") or entry.get("command") or entry.get("invoke")
            assert isinstance(trigger, str) and trigger.strip(), (
                f"next_steps entry missing non-empty trigger: {entry!r}"
            )
            triggers.append(trigger)
        else:
            pytest.fail(f"Unexpected next_steps entry type: {entry!r}")
    return triggers


class TestQuartetSkillFiles:
    """Validate all 4 quartet SKILL.md files for format, contracts, handoffs, and hygiene."""

    @pytest.mark.parametrize("skill_name", QUARTET_SKILLS)
    def test_skill_encoding_and_frontmatter(self, skill_name: str) -> None:
        skill_path = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_path.is_file(), f"Missing skill file: {skill_path}"

        raw = skill_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{skill_path} must be BOM-less UTF-8"
        assert b"\r\n" not in raw, f"{skill_path} must use LF-only line endings"

        text = raw.decode("utf-8")
        frontmatter = _parse_yaml_frontmatter(text)
        assert frontmatter.get("name") == skill_name
        assert frontmatter.get("description"), f"{skill_name} frontmatter description must be non-empty"

    @pytest.mark.parametrize("skill_name", QUARTET_SKILLS)
    def test_skill_emergent_interview_and_handoffs(self, skill_name: str) -> None:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")

        assert "emergent_interview" in text, f"{skill_name} must reference emergent_interview"
        assert "ask_question" in text, f"{skill_name} must reference ask_question"

        for required_link in REQUIRED_HANDOFFS[skill_name]:
            assert required_link in text, f"{skill_name} missing required handoff {required_link}"

        bare_matches = BARE_SLASH_CMD_RE.findall(text)
        assert not bare_matches, f"{skill_name} contains bare slash commands: {bare_matches}"

    @pytest.mark.parametrize("skill_name", QUARTET_SKILLS)
    def test_skill_no_invented_caps_and_public_hygiene(self, skill_name: str) -> None:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")

        for cap_token in FORBIDDEN_CAP_TOKENS:
            assert cap_token not in text, f"{skill_name} must not prescribe cap constant {cap_token}"

        for secret_prefix in FORBIDDEN_SECRET_PREFIXES:
            assert secret_prefix not in text, f"{skill_name} contains secret-like prefix {secret_prefix}"

        for home_path in FORBIDDEN_HOME_PATHS:
            assert home_path not in text, f"{skill_name} contains machine-local path {home_path}"


class TestQuartetSmartScriptPacks:
    """Validate all 4 quartet smartscript.v2 packs and exercise live pack_loader APIs."""

    @pytest.mark.parametrize("pack_name", QUARTET_SKILLS)
    def test_pack_file_format_schema_dag_and_next_steps(self, pack_name: str) -> None:
        pack_path = PACKS_DIR / f"{pack_name}.smartscript.json"
        assert pack_path.is_file(), f"Missing SmartScript pack: {pack_path}"

        raw = pack_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{pack_path} must be BOM-less UTF-8"
        assert b"\r\n" not in raw, f"{pack_path} must use LF-only line endings"

        manifest = json.loads(raw.decode("utf-8"))
        assert isinstance(manifest, dict)
        assert manifest.get("schema") == "smartscript.v2"
        assert manifest.get("id") == pack_name
        assert isinstance(manifest.get("name"), str) and manifest["name"].strip()

        stages = manifest.get("stages")
        assert isinstance(stages, list) and stages
        topo = _assert_acyclic_dag(stages)
        assert len(topo) == len(stages)

        triggers = _extract_next_step_triggers(manifest)
        for trigger in triggers:
            assert SLASH_COMMAND_LINK_RE.search(trigger), (
                f"{pack_name} next_steps trigger must use slashCommand link syntax: {trigger!r}"
            )
            assert not BARE_SLASH_CMD_RE.search(trigger), (
                f"{pack_name} next_steps trigger must not contain bare slash command: {trigger!r}"
            )

    @pytest.mark.parametrize("pack_name", QUARTET_SKILLS)
    def test_pack_loader_live_discover_seal_and_verify(self, pack_name: str) -> None:
        discovered = discover_declarative_packs()
        assert pack_name in discovered, f"{pack_name} not discovered in declarative packs"

        manifest = load_declarative_pack(pack_name)
        assert manifest.get("id") == pack_name
        assert manifest.get("schema") == "smartscript.v2"

        sealed = seal_pack_manifest(manifest, prefer_native=False)
        assert sealed["ok"] is True
        assert sealed["verified"] is True
        digest = sealed["sha256"]
        assert isinstance(digest, str) and len(digest) == 64

        verified = verify_pack_manifest(manifest, expected_sha256=digest, prefer_native=False)
        assert verified["ok"] is True
        assert verified["verified"] is True
        assert verified["sha256"] == digest

        loaded_verified = load_verified_declarative_pack(
            pack_name,
            expected_sha256=digest,
            prefer_native=False,
        )
        assert loaded_verified.get("id") == pack_name

        with pytest.raises(ValueError, match="failed seal verification"):
            load_verified_declarative_pack(
                pack_name,
                expected_sha256="0" * 64,
                prefer_native=False,
            )


class TestAmbitionMaxxPromptResolution:
    """Exercise live @prompt:AmbitionMaxx preset lookup and PromptVault resolution."""

    def test_builtin_preset_and_vault_resolve_ambitionmaxx(self, tmp_path: Path) -> None:
        preset = get_builtin_preset("AmbitionMaxx")
        assert preset is not None
        assert preset.name == "AmbitionMaxx"
        assert "[ambitionmaxx](slashCommand;ambitionmaxx)" in preset.content

        vault = PromptVault(repo_root=tmp_path, global_dir=tmp_path / "global")
        resolution = vault.resolve_text("Apply @prompt:AmbitionMaxx")

        assert not resolution.missing
        assert resolution.total_tokens > 0
        assert resolution.expanded_text.strip()
        assert "@prompt:AmbitionMaxx" not in resolution.expanded_text
        assert "[ambitionmaxx](slashCommand;ambitionmaxx)" in resolution.expanded_text
        assert any(entry.name == "AmbitionMaxx" for entry in resolution.resolved)


class TestQuartetEmergentInterviewExecution:
    """Exercise live emergent_interview pipeline for all 4 quartet skills."""

    @pytest.mark.parametrize("skill_name", QUARTET_SKILLS)
    def test_emergent_interview_end_to_end(self, tmp_path: Path, skill_name: str) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "demo-repo"\nversion = "0.1.0"\n',
            encoding="utf-8",
            newline="\n",
        )

        ctx = inspect_project_context(tmp_path)
        plan = generate_emergent_interview(skill_name, ctx)

        assert plan.skill_name == skill_name
        assert plan.rounds, f"{skill_name} interview plan must have at least one round"

        payload = render_ask_question_payload(plan.rounds[0])
        assert payload, f"{skill_name} rendered ask_question payload must be non-empty"

        answers: dict[str, Any] = {}
        for question_obj, item in zip(plan.rounds[0].questions, payload, strict=True):
            assert isinstance(item["question"], str) and item["question"].strip()
            options = item["options"]
            assert isinstance(options, list) and options
            assert any(opt.startswith("(Recommended) ") for opt in options), (
                f"{skill_name} question {question_obj.key!r} must include a '(Recommended) ' option"
            )
            answers[question_obj.key] = [options[0]] if item["is_multi_select"] else options[0]

        spec = build_parameterized_execution_spec(skill_name, ctx, answers)
        assert spec["skill_name"] == skill_name
        assert isinstance(spec["target_outputs"], list) and spec["target_outputs"]

        serialized = json.dumps(spec, sort_keys=True)
        roundtripped = json.loads(serialized)
        assert roundtripped["skill_name"] == skill_name
