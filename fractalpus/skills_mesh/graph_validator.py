"""Dynamic Skill-Graph & Handoff Topology Validator for Fractalpus skills."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SLASH_COMMAND_EDGE_RE = re.compile(r"\[([^\]]+)\]\(slashCommand;([^)]+)\)")
PLACEHOLDER_TARGET_RE = re.compile(r"^[<{\[].*[>}\]]$")

# Built-in Antigravity slash commands that are valid targets even without a skills/<name>/SKILL.md file.
BUILTIN_SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        "boost",
        "browser",
        "compact",
        "goal",
        "grill-me",
        "learn",
        "plan",
        "schedule",
        "swarm",
        "teamwork",
    }
)

CANONICAL_PERSONALITY_VISIBLE_SKILLS: frozenset[str] = frozenset(
    {
        "megaswarm",
        "ambitionmaxx",
        "anti-monkey-paw",
        "exorcise",
    }
)

CANONICAL_14_VISIBLE_SKILLS: frozenset[str] = frozenset(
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
        "podcast",
        "guide",
    }
)

_TRUTHY_YAML_VALUES: frozenset[str] = frozenset({"true", "yes", "on", "1"})


@dataclass(frozen=True)
class SkillEdge:
    """Directed handoff edge parsed from a SKILL.md slash-command link."""

    source: str
    target: str
    display_text: str
    line_number: int
    mismatched_display: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "display_text": self.display_text,
            "line_number": self.line_number,
            "mismatched_display": self.mismatched_display,
        }


@dataclass(frozen=True)
class SkillNode:
    """Discovered skill node from ``skills/<name>/SKILL.md``."""

    name: str
    skill_md_path: str
    out_targets: tuple[str, ...] = ()
    in_sources: tuple[str, ...] = ()
    hidden: bool = False
    description: str = ""
    frontmatter_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "skill_md_path": self.skill_md_path,
            "out_targets": list(self.out_targets),
            "in_sources": list(self.in_sources),
            "out_degree": len(self.out_targets),
            "in_degree": len(self.in_sources),
            "hidden": self.hidden,
            "description": self.description,
            "frontmatter_name": self.frontmatter_name,
        }


@dataclass
class SkillGraph:
    """Deterministic directed graph of discovered skills and slash-command handoffs."""

    repo_root: str
    nodes: dict[str, SkillNode] = field(default_factory=dict)
    edges: list[SkillEdge] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "nodes": {name: self.nodes[name].to_dict() for name in sorted(self.nodes)},
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass
class SkillGraphValidationReport:
    """Structured topology validation report for a ``SkillGraph``."""

    repo_root: str
    valid: bool
    node_count: int
    edge_count: int
    dangling_edges: list[SkillEdge] = field(default_factory=list)
    malformed_edges: list[SkillEdge] = field(default_factory=list)
    duplicate_node_ids: list[str] = field(default_factory=list)
    mismatched_display_edges: list[SkillEdge] = field(default_factory=list)
    builtin_targets: list[str] = field(default_factory=list)
    placeholder_targets: list[str] = field(default_factory=list)
    self_loops: list[SkillEdge] = field(default_factory=list)
    orphan_skills: list[str] = field(default_factory=list)
    root_entrypoint_skills: list[str] = field(default_factory=list)
    isolated_orphan_skills: list[str] = field(default_factory=list)
    dead_end_cycles: list[list[str]] = field(default_factory=list)
    visible_dead_end_cycles: list[list[str]] = field(default_factory=list)
    visible_skills: list[str] = field(default_factory=list)
    hidden_skills: list[str] = field(default_factory=list)
    isolated_visible_orphans: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "valid": self.valid,
            "node_count": self.node_count,
            "edge_count": self.edge_count,
            "dangling_edges": [edge.to_dict() for edge in self.dangling_edges],
            "malformed_edges": [edge.to_dict() for edge in self.malformed_edges],
            "duplicate_node_ids": list(self.duplicate_node_ids),
            "mismatched_display_edges": [edge.to_dict() for edge in self.mismatched_display_edges],
            "builtin_targets": list(self.builtin_targets),
            "placeholder_targets": list(self.placeholder_targets),
            "self_loops": [edge.to_dict() for edge in self.self_loops],
            "orphan_skills": list(self.orphan_skills),
            "root_entrypoint_skills": list(self.root_entrypoint_skills),
            "isolated_orphan_skills": list(self.isolated_orphan_skills),
            "dead_end_cycles": [list(cycle) for cycle in self.dead_end_cycles],
            "visible_dead_end_cycles": [list(cycle) for cycle in self.visible_dead_end_cycles],
            "visible_skills": list(self.visible_skills),
            "hidden_skills": list(self.hidden_skills),
            "isolated_visible_orphans": list(self.isolated_visible_orphans),
            "summary": self.summary,
        }


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    return Path.cwd().resolve()


def _discover_skill_files(root: Path) -> list[tuple[str, Path]]:
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return []
    discovered: list[tuple[str, Path]] = []
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if skill_md.is_file():
            discovered.append((entry.name, skill_md))
    return discovered


def _strip_yaml_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1]
    return stripped


def _parse_frontmatter(text: str) -> tuple[bool, str, str]:
    """Parse optional YAML frontmatter for (hidden, description, frontmatter_name)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if not lines or lines[0].strip() != "---":
        return False, "", ""

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return False, "", ""

    fm_lines = lines[1:end_idx]
    hidden = False
    description = ""
    frontmatter_name = ""

    idx = 0
    while idx < len(fm_lines):
        raw_line = fm_lines[idx]
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            idx += 1
            continue
        if ":" not in raw_line or raw_line[:1].isspace():
            idx += 1
            continue

        key, raw_value = raw_line.split(":", 1)
        key = key.strip()
        value = raw_value.strip()

        if key == "disable-slash-command":
            hidden = _strip_yaml_quotes(value).lower() in _TRUTHY_YAML_VALUES
        elif key == "name":
            frontmatter_name = _strip_yaml_quotes(value)
        elif key == "description":
            if value in {">", "|", ">-", "|-", ">+", "|+"}:
                block_lines: list[str] = []
                idx += 1
                while idx < len(fm_lines):
                    next_line = fm_lines[idx]
                    if not next_line.strip():
                        block_lines.append("")
                        idx += 1
                        continue
                    if next_line[:1].isspace():
                        block_lines.append(next_line.strip())
                        idx += 1
                        continue
                    break
                if value.startswith("|"):
                    description = "\n".join(block_lines).strip()
                else:
                    description = " ".join(part for part in block_lines if part).strip()
                continue
            description = _strip_yaml_quotes(value)
        idx += 1

    return hidden, description, frontmatter_name


def _parse_skill_edges(skill_name: str, skill_md: Path) -> list[SkillEdge]:
    text = skill_md.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    edges: list[SkillEdge] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in SLASH_COMMAND_EDGE_RE.finditer(line):
            display = match.group(1).strip()
            target = match.group(2).strip()
            normalized_display = display.lstrip("/")
            mismatched = normalized_display != target
            edges.append(
                SkillEdge(
                    source=skill_name,
                    target=target,
                    display_text=display,
                    line_number=line_no,
                    mismatched_display=mismatched,
                )
            )
    return edges


def build_skill_graph(repo_root: Path | str | None = None) -> SkillGraph:
    """Dynamically discover ``skills/*/SKILL.md`` and build a directed handoff graph."""
    root = _resolve_repo_root(repo_root)
    skill_files = _discover_skill_files(root)

    all_edges: list[SkillEdge] = []
    out_map: dict[str, set[str]] = {name: set() for name, _ in skill_files}
    in_map: dict[str, set[str]] = {name: set() for name, _ in skill_files}
    skill_paths: dict[str, Path] = {name: path for name, path in skill_files}
    skill_meta: dict[str, tuple[bool, str, str]] = {}

    for skill_name, skill_md in skill_files:
        text = skill_md.read_text(encoding="utf-8-sig")
        skill_meta[skill_name] = _parse_frontmatter(text)
        parsed = _parse_skill_edges(skill_name, skill_md)
        all_edges.extend(parsed)
        for edge in parsed:
            out_map[skill_name].add(edge.target)
            if edge.target in in_map and edge.target != skill_name:
                in_map[edge.target].add(skill_name)

    nodes: dict[str, SkillNode] = {}
    for skill_name in sorted(skill_paths):
        rel_path = skill_paths[skill_name].relative_to(root).as_posix()
        hidden, description, frontmatter_name = skill_meta[skill_name]
        nodes[skill_name] = SkillNode(
            name=skill_name,
            skill_md_path=rel_path,
            out_targets=tuple(sorted(out_map[skill_name])),
            in_sources=tuple(sorted(in_map[skill_name])),
            hidden=hidden,
            description=description,
            frontmatter_name=frontmatter_name,
        )

    return SkillGraph(
        repo_root=str(root),
        nodes=nodes,
        edges=all_edges,
    )


def _tarjan_sccs(adjacency: dict[str, set[str]]) -> list[list[str]]:
    """Compute strongly connected components deterministically via Tarjan's algorithm."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for neighbor in sorted(adjacency.get(node, ())):
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])

        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            sccs.append(sorted(component))

    for node in sorted(adjacency):
        if node not in indices:
            strongconnect(node)

    return sorted(sccs, key=lambda comp: (comp[0], len(comp)))


def _find_dead_end_cycles(graph: SkillGraph) -> list[list[str]]:
    """Find multi-node strongly connected components with no outgoing edge to another skill."""
    known = set(graph.nodes)
    adjacency: dict[str, set[str]] = {name: set() for name in known}
    for edge in graph.edges:
        if edge.source in known and edge.target in known and edge.target != edge.source:
            adjacency[edge.source].add(edge.target)

    dead_ends: list[list[str]] = []
    for comp in _tarjan_sccs(adjacency):
        if len(comp) < 2:
            continue
        comp_set = set(comp)
        has_exit = any(
            neighbor not in comp_set
            for member in comp
            for neighbor in adjacency.get(member, ())
        )
        if not has_exit:
            dead_ends.append(comp)
    return dead_ends


def validate_skill_graph(
    repo_root: Path | str | None = None,
    *,
    builtin_commands: frozenset[str] = BUILTIN_SLASH_COMMANDS,
) -> SkillGraphValidationReport:
    """Validate skill handoff topology for dangling edges, orphans, self-loops, and dead-end cycles."""
    graph = build_skill_graph(repo_root)
    known = set(graph.nodes)

    dangling_edges: list[SkillEdge] = []
    malformed_edges: list[SkillEdge] = []
    mismatched_display_edges: list[SkillEdge] = []
    builtin_targets: set[str] = set()
    placeholder_targets: set[str] = set()
    self_loops: list[SkillEdge] = []

    for edge in graph.edges:
        if (
            not edge.target
            or not edge.display_text
            or any(ch.isspace() for ch in edge.target)
        ):
            malformed_edges.append(edge)
            continue
        if edge.mismatched_display:
            mismatched_display_edges.append(edge)
        if edge.target == edge.source:
            self_loops.append(edge)
        if edge.target not in known:
            if edge.target in builtin_commands:
                builtin_targets.add(edge.target)
            elif PLACEHOLDER_TARGET_RE.match(edge.target):
                placeholder_targets.add(edge.target)
            else:
                dangling_edges.append(edge)

    orphan_skills: list[str] = []
    root_entrypoint_skills: list[str] = []
    isolated_orphan_skills: list[str] = []
    visible_skills: list[str] = []
    hidden_skills: list[str] = []
    isolated_visible_orphans: list[str] = []
    for name in sorted(graph.nodes):
        node = graph.nodes[name]
        if node.hidden:
            hidden_skills.append(name)
        else:
            visible_skills.append(name)
        if not node.in_sources:
            orphan_skills.append(name)
            non_self_out = [t for t in node.out_targets if t != name]
            if non_self_out:
                root_entrypoint_skills.append(name)
            else:
                isolated_orphan_skills.append(name)
                if not node.hidden:
                    isolated_visible_orphans.append(name)

    dead_end_cycles = _find_dead_end_cycles(graph)
    visible_set = set(visible_skills)
    visible_dead_end_cycles = [
        comp
        for comp in dead_end_cycles
        if any(member in visible_set for member in comp)
        and not (len(visible_set) >= 3 and visible_set.issubset(set(comp)))
    ]
    fm_name_to_dirs: dict[str, list[str]] = {}
    for name in sorted(graph.nodes):
        fm_name = graph.nodes[name].frontmatter_name
        if fm_name:
            fm_name_to_dirs.setdefault(fm_name, []).append(name)
    duplicate_node_ids = sorted(
        fm_name for fm_name, dirs in fm_name_to_dirs.items() if len(dirs) > 1
    )

    valid = (
        not dangling_edges
        and not malformed_edges
        and not duplicate_node_ids
        and not dead_end_cycles
    )

    summary = (
        f"Skill graph {'VALID' if valid else 'INVALID'}: "
        f"{len(graph.nodes)} skills, {len(graph.edges)} handoff edges, "
        f"{len(dangling_edges)} dangling edges, {len(malformed_edges)} malformed edges, "
        f"{len(duplicate_node_ids)} duplicate node IDs, {len(dead_end_cycles)} dead-end cycles, "
        f"{len(self_loops)} self-loops, {len(isolated_orphan_skills)} isolated orphans "
        f"({len(root_entrypoint_skills)} root entrypoints)."
    )

    return SkillGraphValidationReport(
        repo_root=graph.repo_root,
        valid=valid,
        node_count=len(graph.nodes),
        edge_count=len(graph.edges),
        dangling_edges=dangling_edges,
        malformed_edges=malformed_edges,
        duplicate_node_ids=duplicate_node_ids,
        mismatched_display_edges=mismatched_display_edges,
        builtin_targets=sorted(builtin_targets),
        placeholder_targets=sorted(placeholder_targets),
        self_loops=self_loops,
        orphan_skills=orphan_skills,
        root_entrypoint_skills=root_entrypoint_skills,
        isolated_orphan_skills=isolated_orphan_skills,
        dead_end_cycles=dead_end_cycles,
        visible_dead_end_cycles=visible_dead_end_cycles,
        visible_skills=visible_skills,
        hidden_skills=hidden_skills,
        isolated_visible_orphans=isolated_visible_orphans,
        summary=summary,
    )


def validate_visible_skill_mesh(
    repo_root: Path | str | None = None,
    *,
    required_visible_skills: frozenset[str] = CANONICAL_PERSONALITY_VISIBLE_SKILLS,
    expected_visible_skills: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Validate visible slash-command skill mesh invariants on top of ``validate_skill_graph``."""
    graph = build_skill_graph(repo_root)
    report = validate_skill_graph(repo_root)
    violations: list[str] = []

    if report.dangling_edges:
        violations.append(f"dangling_edges: {len(report.dangling_edges)} found")
    if report.visible_dead_end_cycles:
        violations.append(f"visible_dead_end_cycles: {report.visible_dead_end_cycles}")
    if report.isolated_visible_orphans:
        violations.append(f"isolated_visible_orphans: {report.isolated_visible_orphans}")

    for name in sorted(required_visible_skills):
        node = graph.nodes.get(name)
        if node is None:
            violations.append(f"missing_required_visible_skill: {name}")
        elif node.hidden:
            violations.append(f"required_visible_skill_hidden: {name}")

    smartscripts_node = graph.nodes.get("smartscripts")
    if smartscripts_node is None:
        violations.append("missing_smartscripts_skill: smartscripts")
    else:
        if smartscripts_node.frontmatter_name and smartscripts_node.frontmatter_name != "smartscripts":
            violations.append(
                f"smartscripts_frontmatter_name_mismatch: {smartscripts_node.frontmatter_name}"
            )
        if not smartscripts_node.hidden:
            violations.append("smartscripts_must_be_hidden: smartscripts")

    if expected_visible_skills is not None:
        actual_visible = set(report.visible_skills)
        expected_set = set(expected_visible_skills)
        if actual_visible != expected_set:
            missing = sorted(expected_set - actual_visible)
            extra = sorted(actual_visible - expected_set)
            violations.append(
                f"visible_skills_mismatch: missing={missing}, extra={extra}"
            )

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "graph_report": report.to_dict(),
    }


def validate_real_computer_route_mesh(
    workflows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate real-computer 4-gear workflow routes via ``real_computer_route_validator``."""
    from fractalpus.skills_mesh.real_computer_route_validator import (
        validate_real_computer_routes,
    )

    reports = validate_real_computer_routes(workflows)
    invalid_ids = [report.workflow_id for report in reports if not report.valid]
    return {
        "ok": len(invalid_ids) == 0,
        "workflow_count": len(reports),
        "invalid_workflow_ids": invalid_ids,
        "reports": [report.to_dict() for report in reports],
    }
