"""Typed Port Compatibility Graph & fast deterministic DAG solver for SmartScripts.

Pure Python 3.10+ stdlib (zero external dependencies).

Models SmartScript packs as typed producer/consumer nodes over an open,
extensible semantic port hierarchy (never a closed enum). Given desired goal
outputs and optional available inputs, :func:`find_composition_paths` runs a
fast deterministic backward-chaining solver backed by
:class:`graphlib.TopologicalSorter` to produce ranked linear chains and
parallel ``fanout -> join`` DAG composition plans ready to compile into
``smartscript.v2`` manifests.
"""

from __future__ import annotations

import graphlib
import hashlib
import json
import shlex
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "KNOWN_PORT_TYPES",
    "PLAN_SCHEMA_VERSION",
    "CompositionPlan",
    "CompositionPlanNode",
    "PackPortNode",
    "PortEdge",
    "PortSpec",
    "find_composition_paths",
    "infer_ports_for_pack",
    "is_port_compatible",
    "load_port_catalog",
    "normalize_pack_node",
    "register_port_subtype",
    "validate_port_graph",
]

PLAN_SCHEMA_VERSION = "smartscript.v2"

KNOWN_PORT_TYPES: tuple[str, ...] = (
    "Any",
    "JsonObject",
    "Text",
    "GitDiff",
    "RepoGraph",
    "AudioTrack",
    "Transcript",
    "VisualDiff",
    "HtmlArtifact",
    "SecurityReport",
    "DecisionList",
    "BugRepro",
    "RefactorPlan",
    "GhostHandsSession",
    "ReleaseBundle",
    "PodcastEpisode",
    "MarkdownBrief",
    "CueSheet",
    "GitState",
    "ChangelogDraft",
    "AuditReport",
    "WorktreeReport",
    "PrSummary",
    "DialogueScript",
    "ArchitectureTour",
    "DiffReview",
    "CiTriage",
)

# Canonical casing lookup for known port types.
_CANONICAL_PORT_TYPES: dict[str, str] = {t.lower(): t for t in KNOWN_PORT_TYPES}

# Open extensible subtype graph: subtype_lower -> tuple of direct supertype_lower.
_PORT_SUPERTYPES: dict[str, tuple[str, ...]] = {
    "text": ("any",),
    "jsonobject": ("any",),
    "markdownbrief": ("text", "jsonobject"),
    "transcript": ("text",),
    "dialoguescript": ("text", "jsonobject"),
    "changelogdraft": ("markdownbrief",),
    "prsummary": ("markdownbrief",),
    "diffreview": ("markdownbrief",),
    "architecturetour": ("markdownbrief",),
    "auditreport": ("jsonobject",),
    "securityreport": ("auditreport",),
    "worktreereport": ("auditreport",),
    "bugrepro": ("jsonobject",),
    "citriage": ("bugrepro", "auditreport"),
    "refactorplan": ("jsonobject",),
    "decisionlist": ("jsonobject",),
    "gitstate": ("jsonobject",),
    "gitdiff": ("text", "jsonobject"),
    "repograph": ("jsonobject",),
    "visualdiff": ("jsonobject",),
    "htmlartifact": ("text",),
    "audiotrack": ("any",),
    "cuesheet": ("jsonobject",),
    "podcastepisode": ("audiotrack", "jsonobject"),
    "releasebundle": ("jsonobject",),
    "ghosthandssession": ("jsonobject",),
}

# Cost tier defaults (USD, latency ms) when a pack does not declare explicit estimates.
_COST_TIER_DEFAULTS: dict[str, tuple[float, float]] = {
    "s0_deterministic": (0.0, 25.0),
    "s1_light": (0.001, 180.0),
    "s1_jev": (0.002, 250.0),
    "s2_llm": (0.02, 1800.0),
    "s2_media": (0.05, 4000.0),
}

# Curated typed port signatures for well-known catalog packs so composition works
# out of the box even before explicit `consumes`/`produces` fields are added.
_EXACT_PACK_PORTS: dict[str, tuple[tuple[tuple[str, str, bool, str], ...], tuple[tuple[str, str, bool, str], ...]]] = {
    "dev-morning-brief": (
        (),
        (
            ("git_state", "GitState", True, "Current repository git status, branch, and recent commits"),
            ("brief", "MarkdownBrief", True, "Morning engineering status brief"),
        ),
    ),
    "dev-diff-review": (
        (
            ("git_state", "GitState", False, "Optional upstream repository git state"),
        ),
        (
            ("git_diff", "GitDiff", True, "Structured git diff under review"),
            ("security_report", "SecurityReport", True, "Static risk and security observations"),
            ("brief", "MarkdownBrief", True, "Human-readable diff review brief"),
        ),
    ),
    "dev-changelog-draft": (
        (
            ("git_state", "GitState", False, "Optional upstream repository git state"),
        ),
        (
            ("changelog", "ChangelogDraft", True, "Draft changelog grouped by change type"),
            ("brief", "MarkdownBrief", True, "Readable release notes summary"),
        ),
    ),
    "dev-dependency-audit": (
        (
            ("repo_graph", "RepoGraph", False, "Optional upstream repository dependency graph"),
        ),
        (
            ("security_report", "SecurityReport", True, "Dependency vulnerability and license report"),
            ("brief", "MarkdownBrief", True, "Summary of dependency audit findings"),
        ),
    ),
    "dev-dead-code-sweep": (
        (
            ("repo_graph", "RepoGraph", False, "Optional upstream repository symbol/import graph"),
        ),
        (
            ("refactor_plan", "RefactorPlan", True, "Ranked unused-symbol cleanup plan"),
            ("brief", "MarkdownBrief", True, "Summary of dead-code candidates"),
        ),
    ),
    "media-architecture-tour": (
        (
            ("repo_graph", "RepoGraph", False, "Optional upstream repository architecture graph"),
        ),
        (
            ("tour", "ArchitectureTour", True, "Guided walkthrough of repository architecture"),
            ("brief", "MarkdownBrief", True, "Readable architecture tour summary"),
        ),
    ),
    "media-weekly-digest": (
        (
            ("git_state", "GitState", False, "Optional upstream repository git state"),
        ),
        (
            ("brief", "MarkdownBrief", True, "Weekly engineering digest brief"),
            ("dialogue_script", "DialogueScript", True, "Multi-host audio script for the weekly digest"),
        ),
    ),
    "media-pr-explainer": (
        (
            ("git_diff", "GitDiff", False, "Optional upstream git diff to explain"),
        ),
        (
            ("brief", "MarkdownBrief", True, "PR walkthrough brief"),
            ("dialogue_script", "DialogueScript", True, "Multi-host audio script explaining the PR"),
        ),
    ),
    "media-release-announcement": (
        (
            ("changelog", "ChangelogDraft", False, "Optional upstream changelog draft"),
        ),
        (
            ("release_bundle", "ReleaseBundle", True, "Release announcement package and assets"),
            ("brief", "MarkdownBrief", True, "Public-facing release announcement brief"),
        ),
    ),
    "humanize-briefing": (
        (
            ("brief", "MarkdownBrief", True, "Technical markdown brief to humanize"),
        ),
        (
            ("brief", "MarkdownBrief", True, "Plain-language humanized brief"),
            ("html_artifact", "HtmlArtifact", True, "Rendered shareable HTML briefing"),
        ),
    ),
    "podcast-compile": (
        (
            ("dialogue_script", "DialogueScript", True, "Structured multi-host dialogue script"),
        ),
        (
            ("cue_sheet", "CueSheet", True, "Synthesized audio cue sheet with timings"),
            ("podcast_episode", "PodcastEpisode", True, "Compiled podcast episode audio artifact"),
        ),
    ),
    "ci-triage-sniper": (
        (),
        (
            ("ci_triage", "CiTriage", True, "Root-cause CI failure triage report"),
            ("bug_repro", "BugRepro", True, "Minimal reproduction steps for the failing job"),
        ),
    ),
    "ci-unblock": (
        (),
        (
            ("ci_triage", "CiTriage", True, "CI unblock diagnosis and recommended fix"),
            ("bug_repro", "BugRepro", True, "Minimal reproduction steps for the CI blocker"),
        ),
    ),
}


def _canonicalize_type(schema_type: str) -> str:
    cleaned = str(schema_type or "Any").strip()
    if not cleaned:
        return "Any"
    return _CANONICAL_PORT_TYPES.get(cleaned.lower(), cleaned)


def _port_name_for_type(schema_type: str) -> str:
    """Convert ``CamelCase`` port type into a clean ``snake_case`` port name."""
    chars: list[str] = []
    for idx, ch in enumerate(schema_type):
        if ch.isupper():
            if idx > 0 and not schema_type[idx - 1].isupper():
                chars.append("_")
            chars.append(ch.lower())
        elif ch.isalnum():
            chars.append(ch)
        else:
            chars.append("_")
    raw = "".join(chars).strip("_").lower()
    while "__" in raw:
        raw = raw.replace("__", "_")
    return raw or "output"


def register_port_subtype(subtype: str, supertype: str) -> None:
    """Register an open subtype -> supertype relationship in the port hierarchy.

    Safe to call repeatedly; updates both the canonical display-case map and the
    transitive supertype graph.
    """
    sub = str(subtype or "").strip()
    sup = str(supertype or "").strip()
    if not sub or not sup:
        raise ValueError("Both subtype and supertype must be non-empty strings")
    sub_key = sub.lower()
    sup_key = sup.lower()
    _CANONICAL_PORT_TYPES.setdefault(sub_key, sub)
    _CANONICAL_PORT_TYPES.setdefault(sup_key, sup)
    if sub_key == sup_key:
        return
    existing = list(_PORT_SUPERTYPES.get(sub_key, ()))
    if sup_key not in existing:
        existing.append(sup_key)
        _PORT_SUPERTYPES[sub_key] = tuple(existing)


def is_port_compatible(producer_type: str, consumer_type: str) -> bool:
    """Return ``True`` if a port producing *producer_type* satisfies *consumer_type*.

    Rules:
    - Case-insensitive exact match.
    - Consumer type ``Any`` accepts any producer type.
    - Transitive walk over ``_PORT_SUPERTYPES`` with cycle protection.
    - Any structured non-``Text`` type satisfies ``JsonObject``.
    """
    prod = str(producer_type or "").strip().lower()
    cons = str(consumer_type or "").strip().lower()
    if not prod or not cons:
        return False
    if prod == cons:
        return True
    if cons == "any":
        return True

    # Transitive supertype walk with cycle protection.
    visited: set[str] = {prod}
    stack: list[str] = list(_PORT_SUPERTYPES.get(prod, ()))
    while stack:
        current = stack.pop()
        if current == cons:
            return True
        if current in visited:
            continue
        visited.add(current)
        for parent in _PORT_SUPERTYPES.get(current, ()):
            if parent not in visited:
                stack.append(parent)

    # Any structured non-Text type satisfies JsonObject.
    if cons == "jsonobject" and prod not in {"text", "any"}:
        return True

    return False


@dataclass(frozen=True)
class PortSpec:
    """Typed input or output port on a SmartScript pack."""

    port: str
    schema_type: str
    required: bool = True
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "port": self.port,
            "schema_type": self.schema_type,
            "required": self.required,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortSpec:
        if not isinstance(data, Mapping):
            raise TypeError("PortSpec payload must be a mapping")
        if "schema_type" in data and data["schema_type"] is not None:
            raw_type = data["schema_type"]
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise ValueError("PortSpec.schema_type must be a non-empty string")
        elif "type" in data and data["type"] is not None:
            raw_type = data["type"]
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise ValueError("PortSpec.type must be a non-empty string")
        else:
            raw_type = "Any"
        schema_type = _canonicalize_type(raw_type)
        if "port" in data and data["port"] is not None:
            raw_port = data["port"]
            if not isinstance(raw_port, str) or not raw_port.strip():
                raise ValueError("PortSpec.port must be a non-empty string")
        elif "name" in data and data["name"] is not None:
            raw_port = data["name"]
            if not isinstance(raw_port, str) or not raw_port.strip():
                raise ValueError("PortSpec.name must be a non-empty string")
        else:
            raw_port = _port_name_for_type(schema_type)
        raw_required = data.get("required", True)
        if not isinstance(raw_required, bool):
            raise TypeError("PortSpec.required must be a boolean")
        raw_description = data.get("description", "")
        if raw_description is None:
            raw_description = ""
        elif not isinstance(raw_description, str):
            raise ValueError("PortSpec.description must be a string")
        return cls(
            port=raw_port.strip(),
            schema_type=schema_type,
            required=raw_required,
            description=raw_description,
        )


@dataclass(frozen=True)
class PackPortNode:
    """Normalized pack descriptor with typed input/output ports."""

    pack_id: str
    name: str
    category: str
    description: str
    tags: tuple[str, ...]
    consumes: tuple[PortSpec, ...]
    produces: tuple[PortSpec, ...]
    cost_tier: str = "s0_deterministic"
    estimated_cost_usd: float = 0.0
    estimated_latency_ms: float = 25.0
    entrypoint: str | None = None
    source: str = "catalog"
    inferred_ports: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "tags": list(self.tags),
            "consumes": [p.to_dict() for p in self.consumes],
            "produces": [p.to_dict() for p in self.produces],
            "cost_tier": self.cost_tier,
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_latency_ms": self.estimated_latency_ms,
            "entrypoint": self.entrypoint,
            "source": self.source,
            "inferred_ports": self.inferred_ports,
        }


@dataclass(frozen=True)
class PortEdge:
    """Directed typed data edge connecting two nodes in a composition plan."""

    from_node: str
    from_port: str
    to_node: str
    to_port: str
    schema_type: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_node": self.from_node,
            "from_port": self.from_port,
            "to_node": self.to_node,
            "to_port": self.to_port,
            "schema_type": self.schema_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortEdge:
        if not isinstance(data, Mapping):
            raise TypeError("PortEdge payload must be a mapping")
        parsed: dict[str, str] = {}
        for field_name in ("from_node", "from_port", "to_node", "to_port", "schema_type"):
            raw = data.get(field_name)
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"PortEdge.{field_name} must be a non-empty string")
            parsed[field_name] = raw.strip()
        return cls(
            from_node=parsed["from_node"],
            from_port=parsed["from_port"],
            to_node=parsed["to_node"],
            to_port=parsed["to_port"],
            schema_type=_canonicalize_type(parsed["schema_type"]),
        )


@dataclass(frozen=True)
class CompositionPlanNode:
    """Single executable step inside a :class:`CompositionPlan`."""

    node_id: str
    pack_id: str
    layer: int
    consumes: list[dict[str, Any]]
    produces: list[dict[str, Any]]
    input_bindings: dict[str, Any]
    when: str | None = None
    cost_tier: str = "s0_deterministic"
    estimated_cost_usd: float = 0.0
    estimated_latency_ms: float = 25.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "pack_id": self.pack_id,
            "layer": self.layer,
            "consumes": list(self.consumes),
            "produces": list(self.produces),
            "input_bindings": dict(self.input_bindings),
            "when": self.when,
            "cost_tier": self.cost_tier,
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_latency_ms": self.estimated_latency_ms,
        }


@dataclass(frozen=True)
class CompositionPlan:
    """Ranked DAG composition plan satisfying desired goal outputs."""

    plan_id: str
    goal_outputs: list[str]
    available_inputs: list[str]
    nodes: list[CompositionPlanNode]
    edges: list[PortEdge]
    layers: list[list[str]]
    unsatisfied_outputs: list[str]
    estimated_cost_usd: float
    estimated_latency_ms: float
    solve_ms: float
    strategy: str
    schema_version: str = PLAN_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "goal_outputs": list(self.goal_outputs),
            "available_inputs": list(self.available_inputs),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "layers": [list(layer) for layer in self.layers],
            "unsatisfied_outputs": list(self.unsatisfied_outputs),
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "estimated_latency_ms": round(self.estimated_latency_ms, 3),
            "solve_ms": round(self.solve_ms, 3),
            "strategy": self.strategy,
        }

    def to_manifest(
        self,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Compile this composition plan into a ``smartscript.v2`` manifest dict."""
        manifest_name = name or f"composed-{self.plan_id}"
        manifest_desc = description or (
            f"Composed {self.strategy} DAG producing {', '.join(self.goal_outputs) or 'outputs'}"
        )
        steps: list[dict[str, Any]] = []
        deps_by_node: dict[str, list[str]] = {n.node_id: [] for n in self.nodes}
        for edge in self.edges:
            if edge.from_node != "__input__" and edge.from_node not in deps_by_node[edge.to_node]:
                deps_by_node[edge.to_node].append(edge.from_node)

        for node in self.nodes:
            step: dict[str, Any] = {
                "id": node.node_id,
                "pack_id": node.pack_id,
                "layer": node.layer,
                "depends_on": deps_by_node.get(node.node_id, []),
                "consumes": list(node.consumes),
                "produces": list(node.produces),
                "inputs": dict(node.input_bindings),
                "cost_tier": node.cost_tier,
                "estimated_cost_usd": round(node.estimated_cost_usd, 6),
                "estimated_latency_ms": round(node.estimated_latency_ms, 3),
            }
            if node.when is not None:
                step["when"] = node.when
            steps.append(step)

        return {
            "schema_version": self.schema_version,
            "id": manifest_name,
            "name": manifest_name,
            "description": manifest_desc,
            "strategy": self.strategy,
            "goal_outputs": list(self.goal_outputs),
            "available_inputs": list(self.available_inputs),
            "unsatisfied_outputs": list(self.unsatisfied_outputs),
            "layers": [list(layer) for layer in self.layers],
            "edges": [e.to_dict() for e in self.edges],
            "steps": steps,
            "estimates": {
                "cost_usd": round(self.estimated_cost_usd, 6),
                "latency_ms": round(self.estimated_latency_ms, 3),
                "solve_ms": round(self.solve_ms, 3),
            },
        }

    def to_cli_command(self, goal: str | None = None) -> str:
        """Render a deterministic CLI command string representing this composition."""
        target_goal = goal.strip() if isinstance(goal, str) and goal.strip() else (
            "produce " + " and ".join(self.goal_outputs) if self.goal_outputs else "compose smartscript pipeline"
        )
        return f"fractalpus compose {shlex.quote(target_goal)} --dry-run"


def _parse_port_list(raw: Any, *, default_required: bool = True) -> tuple[PortSpec, ...]:
    """Parse explicit ``consumes``/``produces`` list of dicts or strings."""
    if not raw:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    parsed: list[PortSpec] = []
    seen_ports: set[str] = set()
    for item in items:
        if isinstance(item, PortSpec):
            spec = item
        elif isinstance(item, Mapping):
            spec = PortSpec.from_dict(item)
        elif isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if ":" in text:
                port_name, raw_type = text.split(":", 1)
                schema_type = _canonicalize_type(raw_type)
                spec = PortSpec(
                    port=port_name.strip() or _port_name_for_type(schema_type),
                    schema_type=schema_type,
                    required=default_required,
                )
            else:
                schema_type = _canonicalize_type(text)
                spec = PortSpec(
                    port=_port_name_for_type(schema_type),
                    schema_type=schema_type,
                    required=default_required,
                )
        else:
            continue
        if spec.port in seen_ports:
            continue
        seen_ports.add(spec.port)
        parsed.append(spec)
    return tuple(parsed)


def infer_ports_for_pack(
    pack: Mapping[str, Any],
) -> tuple[tuple[PortSpec, ...], tuple[PortSpec, ...], bool]:
    """Return ``(consumes, produces, inferred)`` for a raw pack manifest dict.

    When explicit ``consumes`` or ``produces`` fields exist, parses them and
    returns ``inferred=False``. Otherwise infers rich, composable typed ports
    from ``id``, ``name``, ``category``, ``tags``, ``description``, and
    ``input_schema``.
    """
    has_explicit_consumes = "consumes" in pack and pack.get("consumes") is not None
    has_explicit_produces = "produces" in pack and pack.get("produces") is not None
    if has_explicit_consumes or has_explicit_produces:
        consumes = _parse_port_list(pack.get("consumes"), default_required=True)
        produces = _parse_port_list(pack.get("produces"), default_required=True)
        return consumes, produces, False

    pack_id = str(pack.get("id") or pack.get("pack_id") or pack.get("skill_id") or "").strip().lower()
    if pack_id in _EXACT_PACK_PORTS:
        raw_in, raw_out = _EXACT_PACK_PORTS[pack_id]
        return (
            tuple(PortSpec(*item) for item in raw_in),
            tuple(PortSpec(*item) for item in raw_out),
            True,
        )

    # Keyword / tag / category inference so no pack is ever left without ports.
    name = str(pack.get("name") or "").lower()
    category = str(pack.get("category") or "").lower()
    description = str(pack.get("description") or "").lower()
    tags_raw = pack.get("tags") or ()
    tags = " ".join(str(t).lower() for t in tags_raw) if isinstance(tags_raw, (list, tuple)) else str(tags_raw).lower()
    haystack = " ".join((pack_id, name, category, description, tags))

    inferred_in: list[PortSpec] = []
    inferred_out: list[PortSpec] = []

    def _add_in(port: str, schema_type: str, required: bool = False, desc: str = "") -> None:
        if all(p.port != port for p in inferred_in):
            inferred_in.append(PortSpec(port=port, schema_type=schema_type, required=required, description=desc))

    def _add_out(port: str, schema_type: str, required: bool = True, desc: str = "") -> None:
        if all(p.port != port for p in inferred_out):
            inferred_out.append(PortSpec(port=port, schema_type=schema_type, required=required, description=desc))

    # Input schema hints.
    input_schema = pack.get("input_schema")
    if isinstance(input_schema, Mapping):
        props = input_schema.get("properties")
        if isinstance(props, Mapping):
            prop_keys = {str(k).lower() for k in props}
            if any("diff" in k for k in prop_keys):
                _add_in("git_diff", "GitDiff", required=False, desc="Optional git diff input")
            if any("script" in k or "dialogue" in k for k in prop_keys):
                _add_in("dialogue_script", "DialogueScript", required=False, desc="Optional dialogue script input")
            if any("brief" in k or "markdown" in k for k in prop_keys):
                _add_in("brief", "MarkdownBrief", required=False, desc="Optional markdown brief input")
            if any("audio" in k for k in prop_keys):
                _add_in("audio_track", "AudioTrack", required=False, desc="Optional audio track input")
            if any("changelog" in k for k in prop_keys):
                _add_in("changelog", "ChangelogDraft", required=False, desc="Optional changelog draft input")

    # Domain keyword inference.
    if any(kw in haystack for kw in ("podcast", "tts", "audio-compile", "episode")):
        _add_in("dialogue_script", "DialogueScript", required=False, desc="Dialogue script to render as audio")
        _add_out("cue_sheet", "CueSheet", desc="Compiled audio cue sheet")
        _add_out("podcast_episode", "PodcastEpisode", desc="Compiled podcast episode")
    if "transcript" in haystack or "transcribe" in haystack:
        _add_in("audio_track", "AudioTrack", required=False, desc="Audio track to transcribe")
        _add_out("transcript", "Transcript", desc="Extracted transcript")
    if "changelog" in haystack or "release-note" in haystack or "release notes" in haystack:
        _add_in("git_state", "GitState", required=False, desc="Git state for changelog generation")
        _add_out("changelog", "ChangelogDraft", desc="Draft changelog")
    if "release" in haystack and ("bundle" in haystack or "announcement" in haystack or "ship" in haystack):
        _add_in("changelog", "ChangelogDraft", required=False, desc="Changelog draft for release bundle")
        _add_out("release_bundle", "ReleaseBundle", desc="Release announcement bundle")
    if any(kw in haystack for kw in ("diff", "pr-review", "pr review", "code-review")):
        _add_in("git_state", "GitState", required=False, desc="Repository git state")
        _add_out("git_diff", "GitDiff", desc="Structured diff output")
        _add_out("diff_review", "DiffReview", desc="Diff review findings")
    if any(kw in haystack for kw in ("pr-summary", "pr summary", "pr-explainer", "pull-request")):
        _add_in("git_diff", "GitDiff", required=False, desc="Git diff for PR summary")
        _add_out("pr_summary", "PrSummary", desc="Pull request summary")
    if any(kw in haystack for kw in ("security", "audit", "vulnerability", "secret", "hygiene", "dependency")):
        _add_in("repo_graph", "RepoGraph", required=False, desc="Repository dependency graph")
        _add_out("security_report", "SecurityReport", desc="Security or audit findings")
    if any(kw in haystack for kw in ("worktree", "branch-status", "hygiene")):
        _add_out("worktree_report", "WorktreeReport", desc="Worktree hygiene report")
    if any(kw in haystack for kw in ("dead-code", "refactor", "cleanup", "complexity")):
        _add_in("repo_graph", "RepoGraph", required=False, desc="Repository symbol graph")
        _add_out("refactor_plan", "RefactorPlan", desc="Actionable refactor plan")
    if any(kw in haystack for kw in ("ci-", "ci ", "triage", "unblock", "flake")):
        _add_out("ci_triage", "CiTriage", desc="CI failure triage report")
        _add_out("bug_repro", "BugRepro", desc="Minimal bug reproduction")
    if any(kw in haystack for kw in ("bug", "repro", "crash", "bisect")):
        _add_out("bug_repro", "BugRepro", desc="Bug reproduction bundle")
    if any(kw in haystack for kw in ("architecture", "tour", "repo-map", "repograph", "graph")):
        _add_out("repo_graph", "RepoGraph", desc="Repository structure graph")
        _add_out("architecture_tour", "ArchitectureTour", desc="Guided architecture tour")
    if any(kw in haystack for kw in ("visual", "screenshot", "capture", "ui-diff")):
        _add_out("visual_diff", "VisualDiff", desc="Visual comparison artifact")
    if any(kw in haystack for kw in ("ghost", "browser", "desktop", "ghost_hands")):
        _add_out("ghost_hands_session", "GhostHandsSession", desc="Ghost Hands automation session")
    if any(kw in haystack for kw in ("html", "report-page", "dashboard")):
        _add_in("brief", "MarkdownBrief", required=False, desc="Markdown brief to render as HTML")
        _add_out("html_artifact", "HtmlArtifact", desc="Rendered HTML artifact")
    if any(kw in haystack for kw in ("dialogue", "script", "digest", "explainer")):
        _add_out("dialogue_script", "DialogueScript", desc="Multi-host dialogue script")
    if any(kw in haystack for kw in ("decision", "adr", "options", "matrix")):
        _add_out("decision_list", "DecisionList", desc="Structured decision list")
    if any(kw in haystack for kw in ("git", "status", "morning", "brief", "sync", "fleet")):
        _add_out("git_state", "GitState", desc="Repository git state")

    # Guarantee every pack has at least one output port for composability.
    if not inferred_out:
        inferred_out.append(PortSpec(port="report", schema_type="JsonObject", required=True, description="Structured pack output"))
    if all(p.schema_type not in {"MarkdownBrief", "Text"} for p in inferred_out) and any(
        kw in haystack for kw in ("brief", "summary", "digest", "report", "audit", "review", "tour", "humanize", "explainer")
    ):
        _add_out("brief", "MarkdownBrief", desc="Human-readable markdown summary")

    return tuple(inferred_in), tuple(inferred_out), True


def normalize_pack_node(pack: Mapping[str, Any], *, source: str = "catalog") -> PackPortNode:
    """Normalize a raw pack manifest dict into a :class:`PackPortNode`."""
    pack_id = str(pack.get("id") or pack.get("pack_id") or pack.get("skill_id") or "unknown").strip()
    name = str(pack.get("name") or pack_id).strip()
    category = str(pack.get("category") or "general").strip()
    description = str(pack.get("description") or "").strip()

    raw_tags = pack.get("tags") or ()
    if isinstance(raw_tags, (list, tuple)):
        tags = tuple(str(t).strip() for t in raw_tags if str(t).strip())
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = tuple(t.strip() for t in raw_tags.split(",") if t.strip())
    else:
        tags = ()

    consumes, produces, inferred = infer_ports_for_pack(pack)

    cost_tier = str(pack.get("cost_tier") or "s0_deterministic").strip()
    default_cost, default_latency = _COST_TIER_DEFAULTS.get(cost_tier, (0.0, 25.0))
    raw_cost = pack.get("estimated_cost_usd")
    estimated_cost_usd = float(raw_cost) if raw_cost is not None else default_cost
    raw_latency = pack.get("estimated_latency_ms")
    estimated_latency_ms = float(raw_latency) if raw_latency is not None else default_latency

    entrypoint_raw = pack.get("entrypoint") or pack.get("command")
    entrypoint = str(entrypoint_raw).strip() if entrypoint_raw else None

    return PackPortNode(
        pack_id=pack_id,
        name=name,
        category=category,
        description=description,
        tags=tags,
        consumes=consumes,
        produces=produces,
        cost_tier=cost_tier,
        estimated_cost_usd=estimated_cost_usd,
        estimated_latency_ms=estimated_latency_ms,
        entrypoint=entrypoint,
        source=source,
        inferred_ports=inferred,
        raw=dict(pack),
    )


def _read_json_manifest(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if "id" not in data and "pack_id" not in data and "skill_id" not in data:
        stem = path.name
        if stem.endswith(".smartscript.json"):
            stem = stem[: -len(".smartscript.json")]
        elif stem.endswith(".json"):
            stem = stem[: -len(".json")]
        data["id"] = stem
    return data


def _ingest_discovered_items(
    items: Any,
    *,
    source: str,
    nodes_by_id: dict[str, PackPortNode],
) -> None:
    if isinstance(items, Mapping):
        entries = list(items.items())
    elif isinstance(items, (list, tuple)):
        entries = [(None, item) for item in items]
    else:
        return

    for key, item in entries:
        manifest: dict[str, Any] | None = None
        if isinstance(item, PackPortNode):
            if item.pack_id not in nodes_by_id:
                nodes_by_id[item.pack_id] = item
            continue
        if isinstance(item, Path):
            manifest = _read_json_manifest(item)
        elif isinstance(item, str) and Path(item).is_file():
            manifest = _read_json_manifest(Path(item))
        elif isinstance(item, Mapping):
            manifest = dict(item)
            if key and not (manifest.get("id") or manifest.get("pack_id") or manifest.get("skill_id")):
                manifest["id"] = str(key)
        if manifest is None:
            continue
        node = normalize_pack_node(manifest, source=source)
        if node.pack_id not in nodes_by_id:
            nodes_by_id[node.pack_id] = node


def load_port_catalog(
    *,
    packs_dir: str | Path | None = None,
    library_dir: str | Path | None = None,
    extra_packs: Sequence[PackPortNode | Mapping[str, Any]] | None = None,
) -> list[PackPortNode]:
    """Load and merge SmartScript pack nodes from library and declarative sources.

    Fail-open per source if a discovery module or directory is unavailable.
    Deduplicates by ``pack_id`` (first source wins), then appends *extra_packs*.
    """
    nodes_by_id: dict[str, PackPortNode] = {}

    # 1. Explicit library directory scan if provided.
    if library_dir is not None:
        lib_path = Path(library_dir)
        if lib_path.is_dir():
            for path in sorted(lib_path.rglob("*.json")):
                if not path.is_file():
                    continue
                manifest = _read_json_manifest(path)
                if manifest is not None:
                    node = normalize_pack_node(manifest, source="library")
                    nodes_by_id.setdefault(node.pack_id, node)
    else:
        try:
            from fractalpus.smartscripts.library import discover_library_packs

            discovered_lib = discover_library_packs()
            _ingest_discovered_items(discovered_lib, source="library", nodes_by_id=nodes_by_id)
        except Exception:
            pass

    # 2. Declarative packs directory scan (explicit or via pack_loader).
    if packs_dir is not None:
        pdir = Path(packs_dir)
        if pdir.is_dir():
            for path in sorted(pdir.rglob("*.smartscript.json")):
                if not path.is_file():
                    continue
                manifest = _read_json_manifest(path)
                if manifest is not None:
                    node = normalize_pack_node(manifest, source="declarative")
                    nodes_by_id.setdefault(node.pack_id, node)
    else:
        try:
            from fractalpus.smartscripts.pack_loader import discover_declarative_packs

            discovered_decl = discover_declarative_packs()
            _ingest_discovered_items(discovered_decl, source="declarative", nodes_by_id=nodes_by_id)
        except Exception:
            pass

    # 3. Extra caller-supplied packs (override or append).
    if extra_packs:
        for item in extra_packs:
            if isinstance(item, PackPortNode):
                nodes_by_id.setdefault(item.pack_id, item)
            elif isinstance(item, Mapping):
                node = normalize_pack_node(item, source="extra")
                nodes_by_id.setdefault(node.pack_id, node)

    return list(nodes_by_id.values())


def _normalize_available_inputs(
    available_inputs: Sequence[str] | Mapping[str, str] | None,
) -> dict[str, str]:
    """Return mapping ``input_port_name -> canonical_schema_type``."""
    if available_inputs is None:
        return {}
    if isinstance(available_inputs, Mapping):
        return {str(k).strip(): _canonicalize_type(str(v)) for k, v in available_inputs.items() if str(k).strip()}
    result: dict[str, str] = {}
    for entry in available_inputs:
        text = str(entry).strip()
        if not text:
            continue
        if ":" in text:
            port_name, raw_type = text.split(":", 1)
            schema_type = _canonicalize_type(raw_type)
            result[port_name.strip() or _port_name_for_type(schema_type)] = schema_type
        else:
            schema_type = _canonicalize_type(text)
            result[_port_name_for_type(schema_type)] = schema_type
    return result


def _find_matching_port(
    ports: Sequence[PortSpec],
    target_type: str,
) -> tuple[PortSpec, bool] | None:
    """Return ``(best_port, is_exact_match)`` satisfying *target_type*, or ``None``."""
    target_lower = target_type.strip().lower()
    exact: PortSpec | None = None
    subtype: PortSpec | None = None
    for port in ports:
        prod_lower = port.schema_type.strip().lower()
        if prod_lower == target_lower:
            exact = port
            break
        if subtype is None and is_port_compatible(port.schema_type, target_type):
            subtype = port
    if exact is not None:
        return exact, True
    if subtype is not None:
        return subtype, False
    return None


def _compute_layers_and_latency(
    chosen_nodes: dict[str, PackPortNode],
    edges: Sequence[PortEdge],
) -> tuple[list[list[str]], dict[str, int], float, float]:
    """Use ``graphlib.TopologicalSorter`` to validate acyclicity and assign parallel layers.

    Returns ``(layers, node_layer, total_cost_usd, critical_path_latency_ms)``.
    """
    preds: dict[str, set[str]] = {nid: set() for nid in chosen_nodes}
    for edge in edges:
        if edge.from_node in chosen_nodes and edge.to_node in chosen_nodes:
            preds[edge.to_node].add(edge.from_node)

    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for nid, deps in preds.items():
        sorter.add(nid, *sorted(deps))

    layers: list[list[str]] = []
    node_layer: dict[str, int] = {}
    sorter.prepare()
    layer_idx = 0
    while sorter.is_active():
        ready = sorted(sorter.get_ready())
        if not ready:
            break
        layers.append(ready)
        for nid in ready:
            node_layer[nid] = layer_idx
        sorter.done(*ready)
        layer_idx += 1

    # Critical-path latency (max cumulative latency along any path).
    dp_latency: dict[str, float] = {}
    for layer in layers:
        for nid in layer:
            own = chosen_nodes[nid].estimated_latency_ms
            dep_max = max((dp_latency.get(p, 0.0) for p in preds[nid]), default=0.0)
            dp_latency[nid] = dep_max + own
    critical_path = max(dp_latency.values(), default=0.0)
    total_cost = sum(node.estimated_cost_usd for node in chosen_nodes.values())
    return layers, node_layer, total_cost, critical_path


def _plan_strategy(layers: Sequence[Sequence[str]], unsatisfied: Sequence[str]) -> str:
    if unsatisfied:
        return "partial"
    if not layers:
        return "input_only"
    if any(len(layer) > 1 for layer in layers):
        return "parallel_dag"
    if len(layers) == 1:
        return "single_pack"
    return "linear_chain"


def _materialize_plan(
    chosen_nodes: dict[str, PackPortNode],
    edges: list[PortEdge],
    goal_outputs: list[str],
    input_map: dict[str, str],
    unsatisfied: list[str],
    exact_matches: int,
    solve_start: float,
) -> tuple[CompositionPlan, tuple[int, int, float, float, int]]:
    """Build a :class:`CompositionPlan` and its ranking tuple."""
    layers, node_layer, total_cost, critical_latency = _compute_layers_and_latency(chosen_nodes, edges)

    # Deduplicate edges cleanly while preserving order.
    dedup_edges: list[PortEdge] = []
    seen_edges: set[tuple[str, str, str, str]] = set()
    for edge in edges:
        key = (edge.from_node, edge.from_port, edge.to_node, edge.to_port)
        if key not in seen_edges:
            seen_edges.add(key)
            dedup_edges.append(edge)

    # Build per-node input bindings from resolved edges.
    bindings_by_node: dict[str, dict[str, Any]] = {nid: {} for nid in chosen_nodes}
    for edge in dedup_edges:
        if edge.to_node not in bindings_by_node:
            continue
        if edge.from_node == "__input__":
            bindings_by_node[edge.to_node][edge.to_port] = f"$input.{edge.from_port}"
        else:
            bindings_by_node[edge.to_node][edge.to_port] = f"${edge.from_node}.{edge.from_port}"

    plan_nodes: list[CompositionPlanNode] = []
    for layer in layers:
        for nid in layer:
            pack = chosen_nodes[nid]
            plan_nodes.append(
                CompositionPlanNode(
                    node_id=nid,
                    pack_id=pack.pack_id,
                    layer=node_layer[nid],
                    consumes=[p.to_dict() for p in pack.consumes],
                    produces=[p.to_dict() for p in pack.produces],
                    input_bindings=bindings_by_node.get(nid, {}),
                    cost_tier=pack.cost_tier,
                    estimated_cost_usd=pack.estimated_cost_usd,
                    estimated_latency_ms=pack.estimated_latency_ms,
                )
            )

    sig_payload = json.dumps(
        {
            "goals": goal_outputs,
            "nodes": [n.pack_id for n in plan_nodes],
            "edges": [(e.from_node, e.from_port, e.to_node, e.to_port) for e in dedup_edges],
        },
        sort_keys=True,
    )
    plan_id = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:10]
    solve_ms = (time.perf_counter() - solve_start) * 1000.0
    strategy = _plan_strategy(layers, unsatisfied)

    plan = CompositionPlan(
        plan_id=plan_id,
        goal_outputs=list(goal_outputs),
        available_inputs=list(input_map.values()),
        nodes=plan_nodes,
        edges=dedup_edges,
        layers=layers,
        unsatisfied_outputs=list(unsatisfied),
        estimated_cost_usd=total_cost,
        estimated_latency_ms=critical_latency,
        solve_ms=solve_ms,
        strategy=strategy,
    )

    # Lower tuple is better:
    # 1. fewest unsatisfied goal outputs
    # 2. most exact (non-inferred/exact-type) matches
    # 3. lowest cost USD
    # 4. lowest parallel critical-path latency
    # 5. fewest nodes
    rank_key = (
        len(unsatisfied),
        -exact_matches,
        round(total_cost, 6),
        round(critical_latency, 3),
        len(plan_nodes),
    )
    return plan, rank_key


def _candidate_producers(
    target_type: str,
    catalog: Sequence[PackPortNode],
    *,
    excluded_pack_ids: set[str],
    prefer_exact: bool = True,
) -> list[tuple[PackPortNode, PortSpec, bool]]:
    """Return sorted list of ``(pack, produced_port, is_exact)`` producing *target_type*."""
    matches: list[tuple[PackPortNode, PortSpec, bool]] = []
    for pack in catalog:
        if pack.pack_id in excluded_pack_ids:
            continue
        hit = _find_matching_port(pack.produces, target_type)
        if hit is None:
            continue
        port, is_exact = hit
        matches.append((pack, port, is_exact))

    matches.sort(
        key=lambda item: (
            0 if (prefer_exact and item[2]) else 1,
            1 if item[0].inferred_ports else 0,
            round(item[0].estimated_cost_usd, 6),
            round(item[0].estimated_latency_ms, 3),
            len([p for p in item[0].consumes if p.required]),
            item[0].pack_id,
        )
    )
    return matches


def find_composition_paths(
    goal_outputs: Sequence[str],
    available_inputs: Sequence[str] | Mapping[str, str] | None = None,
    catalog: Sequence[PackPortNode] | None = None,
    *,
    max_depth: int = 6,
    max_plans: int = 5,
    prefer_parallel: bool = True,
) -> list[CompositionPlan]:
    """Solve typed DAG composition plans satisfying *goal_outputs*.

    Uses deterministic backward-chaining with :class:`graphlib.TopologicalSorter`
    for cycle prevention and parallel layer assignment. Handles both linear
    chains (``A -> B -> C``) and parallel ``fanout -> join`` DAGs.

    Returns up to *max_plans* ranked :class:`CompositionPlan` instances.
    """
    solve_start = time.perf_counter()
    goals = [_canonicalize_type(g) for g in goal_outputs if str(g).strip()]
    input_map = _normalize_available_inputs(available_inputs)
    if catalog is None:
        catalog = load_port_catalog()

    if not goals:
        plan, _ = _materialize_plan({}, [], [], input_map, [], 0, solve_start)
        return [plan]

    def _find_input_match(schema_type: str) -> tuple[str, bool] | None:
        target_lower = schema_type.lower()
        for inp_port, inp_type in input_map.items():
            if inp_type.lower() == target_lower:
                return inp_port, True
        for inp_port, inp_type in input_map.items():
            if is_port_compatible(inp_type, schema_type):
                return inp_port, False
        return None

    # Recursive backward chainer returning alternative partial DAG states:
    # state = (nodes_dict, edges_list, exact_match_count)
    State = tuple[dict[str, PackPortNode], list[PortEdge], int]

    def _resolve_pack(
        pack: PackPortNode,
        depth: int,
        active_stack: frozenset[str],
        existing_nodes: dict[str, PackPortNode],
    ) -> list[State]:
        """Resolve all required input ports for *pack*, allowing reuse of existing nodes."""
        if depth > max_depth:
            return []
        node_id = pack.pack_id
        base_nodes = dict(existing_nodes)
        base_nodes[node_id] = pack
        base_edges: list[PortEdge] = []
        base_exact = 0

        required_ports = [p for p in pack.consumes if p.required]
        # Start with one branch and expand across required input ports.
        branches: list[State] = [(base_nodes, base_edges, base_exact)]
        next_stack = active_stack | {pack.pack_id}

        for req in required_ports:
            next_branches: list[State] = []
            for cur_nodes, cur_edges, cur_exact in branches:
                # 1. Check already-chosen nodes in this branch first (reuse / diamond DAG).
                reused = False
                for existing_id, existing_pack in cur_nodes.items():
                    if existing_id == node_id:
                        continue
                    hit = _find_matching_port(existing_pack.produces, req.schema_type)
                    if hit is not None:
                        p_out, is_exact = hit
                        new_edge = PortEdge(
                            from_node=existing_id,
                            from_port=p_out.port,
                            to_node=node_id,
                            to_port=req.port,
                            schema_type=p_out.schema_type,
                        )
                        next_branches.append((dict(cur_nodes), [*cur_edges, new_edge], cur_exact + (1 if is_exact else 0)))
                        reused = True
                        break
                if reused:
                    continue

                # 2. Check available inputs.
                inp_hit = _find_input_match(req.schema_type)
                if inp_hit is not None:
                    inp_port, is_exact = inp_hit
                    new_edge = PortEdge(
                        from_node="__input__",
                        from_port=inp_port,
                        to_node=node_id,
                        to_port=req.port,
                        schema_type=input_map[inp_port],
                    )
                    next_branches.append((dict(cur_nodes), [*cur_edges, new_edge], cur_exact + (1 if is_exact else 0)))
                    continue

                # 3. Backward-chain to candidate upstream producers.
                if depth >= max_depth:
                    continue
                candidates = _candidate_producers(
                    req.schema_type,
                    catalog,
                    excluded_pack_ids=set(next_stack),
                )
                for cand_pack, cand_port, is_exact in candidates[: max(max_plans, 3)]:
                    sub_states = _resolve_pack(cand_pack, depth + 1, next_stack, cur_nodes)
                    for sub_nodes, sub_edges, sub_exact in sub_states:
                        new_edge = PortEdge(
                            from_node=cand_pack.pack_id,
                            from_port=cand_port.port,
                            to_node=node_id,
                            to_port=req.port,
                            schema_type=cand_port.schema_type,
                        )
                        merged_nodes = dict(cur_nodes)
                        merged_nodes.update(sub_nodes)
                        # Cycle check via TopologicalSorter before accepting branch.
                        try:
                            _compute_layers_and_latency(merged_nodes, [*cur_edges, *sub_edges, new_edge])
                        except graphlib.CycleError:
                            continue
                        next_branches.append(
                            (
                                merged_nodes,
                                [*cur_edges, *sub_edges, new_edge],
                                cur_exact + sub_exact + (1 if is_exact else 0),
                            )
                        )
            if not next_branches:
                return []
            # Keep search bounded per expansion to stay well under 10ms.
            branches = next_branches[: max(max_plans * 2, 6)]

        # Also wire optional ports when already satisfied by an available input.
        final_branches: list[State] = []
        optional_ports = [p for p in pack.consumes if not p.required]
        for cur_nodes, cur_edges, cur_exact in branches:
            extra_edges: list[PortEdge] = []
            for opt in optional_ports:
                inp_hit = _find_input_match(opt.schema_type)
                if inp_hit is not None:
                    inp_port, _ = inp_hit
                    extra_edges.append(
                        PortEdge(
                            from_node="__input__",
                            from_port=inp_port,
                            to_node=node_id,
                            to_port=opt.port,
                            schema_type=input_map[inp_port],
                        )
                    )
            final_branches.append((cur_nodes, [*cur_edges, *extra_edges], cur_exact))
        return final_branches

    # Resolve each goal output sequentially while reusing shared upstream nodes.
    states: list[tuple[dict[str, PackPortNode], list[PortEdge], int, list[str]]] = [({}, [], 0, [])]

    for goal in goals:
        next_states: list[tuple[dict[str, PackPortNode], list[PortEdge], int, list[str]]] = []
        for cur_nodes, cur_edges, cur_exact, cur_unsat in states:
            # 1. Satisfied directly by an available input?
            inp_hit = _find_input_match(goal)
            if inp_hit is not None and not cur_nodes:
                _, is_exact = inp_hit
                next_states.append((dict(cur_nodes), list(cur_edges), cur_exact + (1 if is_exact else 0), list(cur_unsat)))
                continue

            # 2. Already produced by a node selected for another goal (shared fanout / reuse)?
            reused_existing = False
            for existing_id, existing_pack in cur_nodes.items():
                hit = _find_matching_port(existing_pack.produces, goal)
                if hit is not None:
                    _, is_exact = hit
                    next_states.append((dict(cur_nodes), list(cur_edges), cur_exact + (1 if is_exact else 0), list(cur_unsat)))
                    reused_existing = True
                    break
            if reused_existing:
                continue

            # 3. Search candidate producers for this goal.
            candidates = _candidate_producers(goal, catalog, excluded_pack_ids=set())
            produced_any = False
            for cand_pack, _cand_port, is_exact in candidates[: max(max_plans * 2, 6)]:
                if cand_pack.pack_id in cur_nodes:
                    continue
                sub_states = _resolve_pack(cand_pack, 0, frozenset(), cur_nodes)
                for sub_nodes, sub_edges, sub_exact in sub_states:
                    merged_nodes = dict(cur_nodes)
                    merged_nodes.update(sub_nodes)
                    merged_edges = [*cur_edges, *sub_edges]
                    try:
                        _compute_layers_and_latency(merged_nodes, merged_edges)
                    except graphlib.CycleError:
                        continue
                    next_states.append(
                        (
                            merged_nodes,
                            merged_edges,
                            cur_exact + sub_exact + (1 if is_exact else 0),
                            list(cur_unsat),
                        )
                    )
                    produced_any = True

            # 4. If nothing could satisfy this goal, keep a partial plan recording it.
            if not produced_any:
                if inp_hit is not None:
                    _, is_exact = inp_hit
                    next_states.append((dict(cur_nodes), list(cur_edges), cur_exact + (1 if is_exact else 0), list(cur_unsat)))
                else:
                    next_states.append((dict(cur_nodes), list(cur_edges), cur_exact, [*cur_unsat, goal]))

        states = next_states[: max(max_plans * 3, 12)]

    # Deduplicate by (pack_id set, unsatisfied outputs), then rank.
    ranked: list[tuple[tuple[int, int, float, float, int], CompositionPlan]] = []
    seen_sigs: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()

    for nodes_dict, edges_list, exact_count, unsat in states:
        sig = (tuple(sorted(nodes_dict.keys())), tuple(unsat))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        try:
            plan, rank_key = _materialize_plan(
                nodes_dict,
                edges_list,
                goals,
                input_map,
                unsat,
                exact_count,
                solve_start,
            )
        except graphlib.CycleError:
            continue

        if prefer_parallel and plan.strategy == "parallel_dag":
            # Mild preference for parallel DAGs over equal-cost linear chains.
            rank_key = (rank_key[0], rank_key[1], rank_key[2], rank_key[3] - 0.001, rank_key[4])
        ranked.append((rank_key, plan))

    ranked.sort(key=lambda item: item[0])
    return [plan for _, plan in ranked[:max_plans]]


def _graph_validation_error(
    error_code: str,
    error: str,
    *,
    node_count: int = 0,
    edge_count: int = 0,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": error_code,
        "error": error,
        "node_count": node_count,
        "edge_count": edge_count,
        "layers": [],
    }


def _parse_validated_ports(
    raw_ports: Any,
    *,
    node_id: str,
    direction: str,
) -> tuple[dict[str, PortSpec] | None, str | None]:
    if raw_ports is None:
        return {}, None
    if not isinstance(raw_ports, (list, tuple)):
        return None, f"node {node_id!r} {direction} must be a list or tuple"
    by_name: dict[str, PortSpec] = {}
    for idx, item in enumerate(raw_ports):
        if isinstance(item, PortSpec):
            spec = item
        elif isinstance(item, Mapping):
            try:
                spec = PortSpec.from_dict(item)
            except (TypeError, ValueError) as exc:
                return None, f"node {node_id!r} {direction}[{idx}] invalid: {exc}"
        else:
            return None, f"node {node_id!r} {direction}[{idx}] must be a PortSpec or mapping"
        if not spec.port or not spec.schema_type:
            return None, f"node {node_id!r} {direction}[{idx}] requires non-empty port and schema_type"
        if spec.port in by_name:
            return None, f"DUPLICATE_PORT:node {node_id!r} has duplicate {direction} port {spec.port!r}"
        by_name[spec.port] = spec
    return by_name, None


def validate_port_graph(
    nodes: Sequence[PackPortNode | CompositionPlanNode | Mapping[str, Any]],
    edges: Sequence[PortEdge | Mapping[str, Any]],
) -> dict[str, Any]:
    """Fail-closed pure-stdlib validation of a SmartScript port graph.

    Validates:
    - ``nodes`` and ``edges`` container/item payload types (no silent coercion).
    - Unique node IDs and unique per-node ``consumes``/``produces`` port names.
    - Unique directed edges ``(from_node, from_port, to_node, to_port)``.
    - No dangling node or port references (``"__input__"`` allowed as source).
    - Strict port type compatibility via :func:`is_port_compatible`.
    - Acyclicity via :class:`graphlib.TopologicalSorter`.
    """
    if not isinstance(nodes, (list, tuple)):
        return _graph_validation_error("INVALID_SCHEMA", "nodes must be a list or tuple")
    if not isinstance(edges, (list, tuple)):
        return _graph_validation_error("INVALID_SCHEMA", "edges must be a list or tuple")

    consumes_by_node: dict[str, dict[str, PortSpec]] = {}
    produces_by_node: dict[str, dict[str, PortSpec]] = {}

    for idx, item in enumerate(nodes):
        if isinstance(item, PackPortNode):
            node_id = item.pack_id.strip() if isinstance(item.pack_id, str) else ""
            raw_consumes: Any = item.consumes
            raw_produces: Any = item.produces
        elif isinstance(item, CompositionPlanNode):
            node_id = item.node_id.strip() if isinstance(item.node_id, str) else ""
            raw_consumes = item.consumes
            raw_produces = item.produces
        elif isinstance(item, Mapping):
            raw_id = item.get("node_id")
            if raw_id is None:
                raw_id = item.get("id")
            if raw_id is None:
                raw_id = item.get("pack_id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                return _graph_validation_error(
                    "INVALID_SCHEMA",
                    f"nodes[{idx}] requires a non-empty string node_id/id/pack_id",
                )
            node_id = raw_id.strip()
            raw_consumes = item.get("consumes")
            raw_produces = item.get("produces")
        else:
            return _graph_validation_error(
                "INVALID_SCHEMA",
                f"nodes[{idx}] must be a node object or mapping",
            )

        if not node_id:
            return _graph_validation_error(
                "INVALID_SCHEMA",
                f"nodes[{idx}] has empty node_id",
            )
        if node_id == "__input__":
            return _graph_validation_error(
                "INVALID_SCHEMA",
                f"nodes[{idx}] cannot use reserved node_id '__input__'",
            )
        if node_id in consumes_by_node:
            return _graph_validation_error(
                "DUPLICATE_NODE_ID",
                f"duplicate node_id {node_id!r}",
                node_count=len(consumes_by_node),
            )

        consumes_map, err = _parse_validated_ports(raw_consumes, node_id=node_id, direction="consumes")
        if err is not None or consumes_map is None:
            code = "DUPLICATE_PORT" if err and err.startswith("DUPLICATE_PORT:") else "INVALID_SCHEMA"
            msg = err.removeprefix("DUPLICATE_PORT:") if err else "invalid consumes"
            return _graph_validation_error(code, msg, node_count=len(consumes_by_node))

        produces_map, err = _parse_validated_ports(raw_produces, node_id=node_id, direction="produces")
        if err is not None or produces_map is None:
            code = "DUPLICATE_PORT" if err and err.startswith("DUPLICATE_PORT:") else "INVALID_SCHEMA"
            msg = err.removeprefix("DUPLICATE_PORT:") if err else "invalid produces"
            return _graph_validation_error(code, msg, node_count=len(consumes_by_node))

        consumes_by_node[node_id] = consumes_map
        produces_by_node[node_id] = produces_map

    node_count = len(consumes_by_node)
    seen_edges: set[tuple[str, str, str, str]] = set()
    preds: dict[str, set[str]] = {nid: set() for nid in consumes_by_node}

    for idx, raw_edge in enumerate(edges):
        if isinstance(raw_edge, PortEdge):
            edge_data = raw_edge.to_dict()
            try:
                edge = PortEdge.from_dict(edge_data)
            except (TypeError, ValueError) as exc:
                return _graph_validation_error(
                    "INVALID_SCHEMA",
                    f"edges[{idx}] invalid: {exc}",
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )
        elif isinstance(raw_edge, Mapping):
            try:
                edge = PortEdge.from_dict(raw_edge)
            except (TypeError, ValueError) as exc:
                return _graph_validation_error(
                    "INVALID_SCHEMA",
                    f"edges[{idx}] invalid: {exc}",
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )
        else:
            return _graph_validation_error(
                "INVALID_SCHEMA",
                f"edges[{idx}] must be a PortEdge or mapping",
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        edge_key = (edge.from_node, edge.from_port, edge.to_node, edge.to_port)
        if edge_key in seen_edges:
            return _graph_validation_error(
                "DUPLICATE_EDGE",
                f"duplicate edge {edge.from_node}.{edge.from_port} -> {edge.to_node}.{edge.to_port}",
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        if edge.from_node != "__input__" and edge.from_node not in produces_by_node:
            return _graph_validation_error(
                "DANGLING_NODE",
                f"edge source node {edge.from_node!r} does not exist",
                node_count=node_count,
                edge_count=len(seen_edges),
            )
        if edge.to_node not in consumes_by_node:
            return _graph_validation_error(
                "DANGLING_NODE",
                f"edge target node {edge.to_node!r} does not exist",
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        cons_spec = consumes_by_node[edge.to_node].get(edge.to_port)
        if cons_spec is None:
            return _graph_validation_error(
                "DANGLING_PORT",
                f"target node {edge.to_node!r} has no consumes port {edge.to_port!r}",
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        if edge.from_node == edge.to_node:
            return _graph_validation_error(
                "CYCLE_DETECTED",
                f"self-loop detected on node {edge.from_node!r}",
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        if edge.from_node != "__input__":
            prod_spec = produces_by_node[edge.from_node].get(edge.from_port)
            if prod_spec is None:
                return _graph_validation_error(
                    "DANGLING_PORT",
                    f"source node {edge.from_node!r} has no produces port {edge.from_port!r}",
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )
            if not is_port_compatible(prod_spec.schema_type, edge.schema_type):
                return _graph_validation_error(
                    "INCOMPATIBLE_PORT_TYPE",
                    (
                        f"edge schema_type {edge.schema_type!r} is incompatible with producer "
                        f"{edge.from_node}.{edge.from_port} ({prod_spec.schema_type})"
                    ),
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )
            if not is_port_compatible(prod_spec.schema_type, cons_spec.schema_type):
                return _graph_validation_error(
                    "INCOMPATIBLE_PORT_TYPE",
                    (
                        f"incompatible port types: {edge.from_node}.{edge.from_port} "
                        f"({prod_spec.schema_type}) -> {edge.to_node}.{edge.to_port} "
                        f"({cons_spec.schema_type})"
                    ),
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )

        if not is_port_compatible(edge.schema_type, cons_spec.schema_type):
            return _graph_validation_error(
                "INCOMPATIBLE_PORT_TYPE",
                (
                    f"edge schema_type {edge.schema_type!r} is incompatible with "
                    f"{edge.to_node}.{edge.to_port} ({cons_spec.schema_type})"
                ),
                node_count=node_count,
                edge_count=len(seen_edges),
            )

        seen_edges.add(edge_key)
        if edge.from_node != "__input__":
            preds[edge.to_node].add(edge.from_node)

    # Check that all required consumer ports are wired by an incoming edge.
    wired_inputs: set[tuple[str, str]] = {
        (e_to, e_port) for (_from, _from_port, e_to, e_port) in seen_edges
    }
    for nid in sorted(consumes_by_node):
        for port_name, spec in sorted(consumes_by_node[nid].items()):
            if spec.required and (nid, port_name) not in wired_inputs:
                return _graph_validation_error(
                    "UNSATISFIED_REQUIRED_PORT",
                    f"node {nid!r} required consumes port {port_name!r} ({spec.schema_type}) has no incoming edge",
                    node_count=node_count,
                    edge_count=len(seen_edges),
                )

    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for nid, deps in preds.items():
        sorter.add(nid, *sorted(deps))

    layers: list[list[str]] = []
    try:
        sorter.prepare()
        while sorter.is_active():
            ready = sorted(sorter.get_ready())
            if not ready:
                break
            layers.append(ready)
            sorter.done(*ready)
    except graphlib.CycleError as exc:
        return _graph_validation_error(
            "CYCLE_DETECTED",
            f"cycle detected in port graph: {exc}",
            node_count=node_count,
            edge_count=len(seen_edges),
        )

    return {
        "ok": True,
        "error_code": "",
        "error": "",
        "node_count": node_count,
        "edge_count": len(seen_edges),
        "layers": layers,
    }
