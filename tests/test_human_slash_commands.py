"""Behavioral tests for clean human-facing `/` slash commands (v5.5.1)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.docs_sync import s0_facts
from fractalpus.skills_mesh.graph_validator import (
    validate_skill_graph,
    validate_visible_skill_mesh,
)
from fractalpus.skills_mesh.handoff_auditor import (
    audit_canonical_skill_invariants,
    audit_handoffs,
    audit_skill_descriptions,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_VISIBLE_HUMAN_SKILLS: frozenset[str] = frozenset(
    {
        "fractalpus",
        "megaswarm",
        "ambitionmaxx",
        "anti-monkey-paw",
        "exorcise",
        "ghost-hands",
        "swarm-status",
        "update",
        "setup",
        "plan",
        "prompts",
        "feedback",
        "depot-contribute",
        "podcast",
        "guide",
    }
)

CORE_USER_INVOCABLE_SKILLS = EXPECTED_VISIBLE_HUMAN_SKILLS

CORE_INTERNAL_HIDDEN_SKILLS: frozenset[str] = frozenset(
    {
        "l0",
        "l1",
        "l2",
        "l3",
    }
)


def _frontmatter(skill_name: str) -> str:
    text = (REPO_ROOT / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
    m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    assert m is not None, f"skills/{skill_name}/SKILL.md missing YAML frontmatter"
    return m.group(1)


def _is_hidden(skill_name: str) -> bool:
    fm = _frontmatter(skill_name)
    m = re.search(r"^disable-slash-command\s*:\s*([^#\r\n]*)", fm, re.MULTILINE | re.IGNORECASE)
    if m is None:
        return False
    return m.group(1).strip().strip('"').strip("'").lower() in {"true", "yes", "on", "1"}


def _classify_skills() -> tuple[list[str], list[str], list[str]]:
    all_skills = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    visible = [name for name in all_skills if not _is_hidden(name)]
    hidden = [name for name in all_skills if _is_hidden(name)]
    return all_skills, visible, hidden


def _extract_description(skill_name: str, root: Path = REPO_ROOT) -> str:
    text = (root / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
    m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    assert m is not None, f"skills/{skill_name}/SKILL.md missing YAML frontmatter"
    fm = m.group(1)
    dm = re.search(r"^description\s*:\s*(.+)$", fm, re.MULTILINE)
    assert dm is not None, f"skills/{skill_name}/SKILL.md missing description"
    return dm.group(1).strip().strip('"').strip("'")


def _write_skill(
    root: Path,
    name: str,
    *,
    description: str = "Short action summary (Fractalpus)",
    hidden: bool = False,
    body: str = "",
) -> Path:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm_lines = [
        "---",
        f"name: {name}",
        f'description: "{description}"',
    ]
    if hidden:
        fm_lines.append("disable-slash-command: true")
    fm_lines.append("---")
    content = "\n".join(fm_lines) + "\n\n" + (body or f"# {name}\n")
    path = skill_dir / "SKILL.md"
    path.write_text(content, encoding="utf-8")
    return path


def test_skill_visibility_classification_matches_s0_facts() -> None:
    all_skills, visible, hidden = _classify_skills()

    assert len(all_skills) >= 1
    assert len(visible) == len(EXPECTED_VISIBLE_HUMAN_SKILLS)
    assert set(visible).isdisjoint(hidden)
    assert set(visible) == EXPECTED_VISIBLE_HUMAN_SKILLS
    assert CORE_INTERNAL_HIDDEN_SKILLS <= set(hidden)
    assert "smartscripts" in hidden
    assert "ship" in hidden

    smartscripts_fm = _frontmatter("smartscripts")
    assert re.search(r"^name\s*:\s*smartscripts\s*$", smartscripts_fm, re.MULTILINE)
    assert _is_hidden("smartscripts")

    facts = s0_facts.collect_canonical_facts(REPO_ROOT)
    assert facts["skill_count"] == len(all_skills)
    assert facts["user_invocable_skills"] == visible
    assert facts["user_invocable_skill_count"] == len(visible)


def test_plugin_suggested_prompts_exclude_internal_commands() -> None:
    _all_skills, visible, hidden = _classify_skills()
    visible_set = set(visible)

    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    prompts = plugin.get("suggestedPrompts")
    assert isinstance(prompts, list) and len(prompts) >= 1

    for prompt in prompts:
        assert isinstance(prompt, str) and prompt.startswith("/")
        cmd = prompt.split()[0].lstrip("/")
        assert cmd in visible_set, f"Unexpected suggested prompt command: /{cmd}"
        for internal in hidden:
            assert not re.search(rf"(?<![\w-])/{re.escape(internal)}(?![\w-])", prompt), (
                f"Internal command /{internal} leaked into suggestedPrompts: {prompt!r}"
            )


def test_agents_slash_commands_autogen_lists_only_user_invocable_skills() -> None:
    _all_skills, visible, hidden = _classify_skills()

    agents = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    m = re.search(
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START\s*-->(.*?)"
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END\s*-->",
        agents,
        re.DOTALL,
    )
    assert m is not None, "Missing SLASH_COMMANDS autogen block in rules/AGENTS.md"
    block = m.group(1)

    for skill_name in visible:
        token = f"[{skill_name}](slashCommand;{skill_name})"
        assert token in block, f"Missing {token} in SLASH_COMMANDS block"

    for internal in hidden:
        token = f"[{internal}](slashCommand;{internal})"
        assert token not in block, (
            f"Hidden internal skill {token} leaked into SLASH_COMMANDS block"
        )


def test_render_slash_commands_prefers_user_invocable_skills() -> None:
    rendered = s0_facts._render_slash_commands(
        {
            "skills": ["alpha", "beta", "gamma"],
            "user_invocable_skills": ["alpha", "gamma"],
        }
    )
    assert rendered == "[alpha](slashCommand;alpha) · [gamma](slashCommand;gamma)"

    fallback = s0_facts._render_slash_commands({"skills": ["alpha", "beta"]})
    assert fallback == "[alpha](slashCommand;alpha) · [beta](slashCommand;beta)"


def test_visible_skill_descriptions_obey_mobile_first_contract() -> None:
    findings = audit_skill_descriptions(REPO_ROOT)
    assert findings == [], f"Unexpected skill description findings: {findings}"

    _all_skills, visible, _hidden = _classify_skills()
    assert set(visible) == EXPECTED_VISIBLE_HUMAN_SKILLS
    for skill_name in visible:
        desc = _extract_description(skill_name)
        assert not desc.startswith("Fractalpus"), (
            f"skills/{skill_name}/SKILL.md description must not start with 'Fractalpus': {desc!r}"
        )
        assert desc.endswith("(Fractalpus)"), (
            f"skills/{skill_name}/SKILL.md description must end with '(Fractalpus)': {desc!r}"
        )
        prefix = desc[: -len("(Fractalpus)")].rstrip()
        assert len(prefix) <= 80, (
            f"skills/{skill_name}/SKILL.md description prefix exceeds 80 chars ({len(prefix)}): {desc!r}"
        )


def test_live_skill_mesh_has_zero_dangling_links_and_zero_visible_orphans() -> None:
    graph_report = validate_skill_graph(REPO_ROOT)
    assert graph_report.dangling_edges == []
    assert graph_report.visible_dead_end_cycles == []
    assert graph_report.isolated_visible_orphans == []

    mesh_report = validate_visible_skill_mesh(
        REPO_ROOT,
        expected_visible_skills=EXPECTED_VISIBLE_HUMAN_SKILLS,
    )
    assert mesh_report["graph_report"]["dangling_edges"] == []
    assert mesh_report["graph_report"]["isolated_visible_orphans"] == []
    assert mesh_report["ok"] is True, mesh_report["violations"]

    handoff_report = audit_handoffs(
        REPO_ROOT,
        check_skill_descriptions=True,
        check_canonical_invariants=True,
    )
    assert handoff_report.ok is True, handoff_report.findings


def test_synthetic_audit_skill_descriptions_enforces_mobile_first_rules(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "valid-skill",
        description="Run a quick check across active workstreams (Fractalpus)",
    )
    _write_skill(
        tmp_path,
        "brand-colon",
        description="Fractalpus: Run a quick check (Fractalpus)",
    )
    _write_skill(
        tmp_path,
        "brand-space",
        description="Fractalpus runs a quick check (Fractalpus)",
    )
    _write_skill(
        tmp_path,
        "too-long",
        description="A" * 81 + " (Fractalpus)",
    )
    _write_skill(
        tmp_path,
        "no-end-tag",
        description="Run a quick check without the required suffix",
    )
    _write_skill(
        tmp_path,
        "hidden-internal",
        description="Fractalpus internal skill without end tag " + ("X" * 90),
        hidden=True,
    )

    findings = audit_skill_descriptions(tmp_path)
    codes = {(Path(f.file).parent.name, f.rule) for f in findings}

    assert ("brand-colon", "skill_description_brand_prefix") in codes
    assert ("brand-space", "skill_description_brand_prefix") in codes
    assert ("too-long", "skill_description_too_long") in codes
    assert ("no-end-tag", "skill_description_missing_end_tag") in codes
    assert all(Path(f.file).parent.name != "valid-skill" for f in findings)
    assert all(Path(f.file).parent.name != "hidden-internal" for f in findings)


def test_synthetic_canonical_invariants_and_visible_mesh_gate(tmp_path: Path) -> None:
    clean_root = tmp_path / "clean"
    ordered = sorted(EXPECTED_VISIBLE_HUMAN_SKILLS)
    for idx, name in enumerate(ordered):
        nxt = ordered[(idx + 1) % len(ordered)]
        extra = "\nHelper: [smartscripts](slashCommand;smartscripts)\n" if idx == 0 else ""
        _write_skill(
            clean_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n{extra}",
        )
    _write_skill(
        clean_root,
        "smartscripts",
        description="Internal smartscripts helper (Fractalpus)",
        hidden=True,
    )

    assert audit_canonical_skill_invariants(clean_root) == []

    clean_graph = validate_skill_graph(clean_root)
    assert clean_graph.dangling_edges == []
    assert clean_graph.visible_dead_end_cycles == []
    assert clean_graph.isolated_visible_orphans == []

    clean_mesh = validate_visible_skill_mesh(
        clean_root,
        expected_visible_skills=EXPECTED_VISIBLE_HUMAN_SKILLS,
    )
    assert clean_mesh["graph_report"]["dangling_edges"] == []
    assert clean_mesh["graph_report"]["isolated_visible_orphans"] == []
    assert clean_mesh["ok"] is True, clean_mesh["violations"]

    clean_handoff = audit_handoffs(
        clean_root,
        check_skill_descriptions=True,
        check_canonical_invariants=True,
    )
    assert clean_handoff.ok is True, clean_handoff.findings

    # Missing ambitionmaxx
    missing_root = tmp_path / "missing-ambitionmaxx"
    for idx, name in enumerate(ordered):
        if name == "ambitionmaxx":
            continue
        nxt = ordered[(idx + 1) % len(ordered)]
        _write_skill(
            missing_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n",
        )
    _write_skill(missing_root, "smartscripts", hidden=True)
    missing_findings = audit_canonical_skill_invariants(missing_root)
    assert missing_findings, "Expected finding when ambitionmaxx is missing"

    # Hidden ambitionmaxx
    hidden_amb_root = tmp_path / "hidden-ambitionmaxx"
    for idx, name in enumerate(ordered):
        nxt = ordered[(idx + 1) % len(ordered)]
        _write_skill(
            hidden_amb_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            hidden=(name == "ambitionmaxx"),
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n",
        )
    _write_skill(hidden_amb_root, "smartscripts", hidden=True)
    hidden_amb_findings = audit_canonical_skill_invariants(hidden_amb_root)
    assert hidden_amb_findings, "Expected finding when ambitionmaxx is hidden"

    # Visible smartscripts
    visible_ss_root = tmp_path / "visible-smartscripts"
    for idx, name in enumerate(ordered):
        nxt = ordered[(idx + 1) % len(ordered)]
        _write_skill(
            visible_ss_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n",
        )
    _write_skill(visible_ss_root, "smartscripts", hidden=False)
    visible_ss_findings = audit_canonical_skill_invariants(visible_ss_root)
    assert visible_ss_findings, "Expected finding when smartscripts is visible"

    # Dangling edge + isolated visible orphan
    broken_mesh_root = tmp_path / "broken-mesh"
    for name in ordered:
        body = (
            f"# {name}\n\nBroken: [ghost](slashCommand;does-not-exist)\n"
            if name == "fractalpus"
            else f"# {name}\n"
        )
        _write_skill(
            broken_mesh_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=body,
        )
    _write_skill(broken_mesh_root, "smartscripts", hidden=True)
    broken_mesh = validate_visible_skill_mesh(
        broken_mesh_root,
        expected_visible_skills=EXPECTED_VISIBLE_HUMAN_SKILLS,
    )
    assert broken_mesh["ok"] is False
    assert broken_mesh["graph_report"]["dangling_edges"]
    assert broken_mesh["graph_report"]["isolated_visible_orphans"]


def test_visible_dead_end_cycles_distinguishes_full_mesh_and_hidden_cycles(tmp_path: Path) -> None:
    # Full 100%-connected visible mesh + hidden internal mutual ref -> PASS
    healthy_root = tmp_path / "healthy"
    ordered = sorted(EXPECTED_VISIBLE_HUMAN_SKILLS)
    for idx, name in enumerate(ordered):
        nxt = ordered[(idx + 1) % len(ordered)]
        _write_skill(
            healthy_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n",
        )
    _write_skill(
        healthy_root,
        "smartscripts",
        description="Internal smartscripts helper (Fractalpus)",
        hidden=True,
    )
    _write_skill(
        healthy_root,
        "internal-a",
        hidden=True,
        body="# internal-a\n\nSee [internal-b](slashCommand;internal-b)\n",
    )
    _write_skill(
        healthy_root,
        "internal-b",
        hidden=True,
        body="# internal-b\n\nSee [internal-a](slashCommand;internal-a)\n",
    )

    healthy_report = validate_skill_graph(healthy_root)
    assert healthy_report.visible_dead_end_cycles == []
    assert ["internal-a", "internal-b"] in healthy_report.dead_end_cycles

    healthy_mesh = validate_visible_skill_mesh(
        healthy_root,
        expected_visible_skills=EXPECTED_VISIBLE_HUMAN_SKILLS,
    )
    assert healthy_mesh["ok"] is True, healthy_mesh["violations"]

    # Trapped visible sub-cycle (trap-a <-> trap-b) detached from main visible mesh -> FAIL
    trapped_root = tmp_path / "trapped"
    for idx, name in enumerate(ordered):
        nxt = ordered[(idx + 1) % len(ordered)]
        _write_skill(
            trapped_root,
            name,
            description=f"Run {name} workflow cleanly (Fractalpus)",
            body=f"# {name}\n\nNext: [{nxt}](slashCommand;{nxt})\n",
        )
    _write_skill(trapped_root, "smartscripts", hidden=True)
    _write_skill(
        trapped_root,
        "trap-a",
        description="Trapped visible skill A (Fractalpus)",
        body="# trap-a\n\nSee [trap-b](slashCommand;trap-b)\n",
    )
    _write_skill(
        trapped_root,
        "trap-b",
        description="Trapped visible skill B (Fractalpus)",
        body="# trap-b\n\nSee [trap-a](slashCommand;trap-a)\n",
    )

    trapped_report = validate_skill_graph(trapped_root)
    assert ["trap-a", "trap-b"] in trapped_report.visible_dead_end_cycles

    trapped_mesh = validate_visible_skill_mesh(
        trapped_root,
        expected_visible_skills=EXPECTED_VISIBLE_HUMAN_SKILLS | {"trap-a", "trap-b"},
    )
    assert trapped_mesh["ok"] is False
    assert any("visible_dead_end_cycles" in v for v in trapped_mesh["violations"])
