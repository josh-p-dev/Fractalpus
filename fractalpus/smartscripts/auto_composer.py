"""Auto-Composer ("Thinking With Portals") for recursive SmartScript composition.

Pure Python 3.10+ stdlib, Yin-Yang 3-Gear architecture:
- Gear 2A (DeepSeek S2, fail-open): synthesizes ``PortalCompositionV1`` DAGs
  where SmartScript A calls SmartScript B through typed JSON portals, with a
  deterministic topological keyword fallback when offline/unconfigured.
- Gear 1 (Jev S1, fail-open): appraises candidate portal graphs on goal
  coverage, complexity, safety gates, and portal reuse before graduation.
- Gear 0 (Blood / Stdlib S0, fail-closed): validates DAG acyclicity via
  ``graphlib.TopologicalSorter``, recursive composition cycle detection via
  ``visited_stack`` (no arbitrary depth caps), unknown/unhealthy target
  rejection, G9 clock/timer ban, secret-leak scrubbing, and input/output key
  wiring continuity.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import graphlib
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from fractalpus.smartscripts.dag import (
    ALL_NODE_KINDS,
    ALLOWED_JEV_WIRE_TYPES,
    PLAN_SCHEMA_VERSION,
    canonical_hash,
    canonical_json_dumps,
    compile_dag,
)

PORTAL_SCHEMA_VERSION = "portal.composition.v1"

PORTAL_CATALOG_KINDS: frozenset[str] = frozenset(
    {"smartscript", "cli", "blood", "embedded_s2", "jev_s1"}
)
PORTAL_NODE_KINDS: frozenset[str] = frozenset(
    {"call", "det", "embedded_s2", "jev_s1", "branch"}
)

_G9_BANNED_TOKENS: frozenset[str] = frozenset(
    {
        "clock",
        "timer",
        "cron",
        "interval",
        "interval_s",
        "interval_ms",
        "schedule",
        "scheduled",
        "scheduled_at",
        "sleep",
        "sleep_s",
        "delay",
        "delay_s",
        "timeout_poll",
        "poll_timer",
        "wall_clock",
        "wall_clock_trigger",
        "clock_trigger",
        "heartbeat",
        "periodic",
        "tick_s",
    }
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b")),
)

_BINDING_REF_RE = re.compile(
    r"^(?:\$([A-Za-z0-9_.-]+)\.([A-Za-z0-9_.-]+)|\{\{\s*([A-Za-z0-9_.-]+)\.([A-Za-z0-9_.-]+)\s*\}\})$"
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_NATIVE_BLOOD_VERBS: tuple[dict[str, Any], ...] = (
    {
        "id": "blood:humanizer",
        "kind": "blood",
        "inputs": ("text", "tone"),
        "outputs": ("humanized_text",),
        "description": "Rewrite or polish prose into natural human cadence.",
        "command": "fractalpus humanizer",
        "tags": ("blood", "humanizer", "writing", "prose"),
    },
    {
        "id": "blood:podcast",
        "kind": "blood",
        "inputs": ("source_text", "style"),
        "outputs": ("audio_artifact", "transcript"),
        "description": "Synthesize multi-speaker podcast dialogue and audio.",
        "command": "fractalpus podcast",
        "tags": ("blood", "podcast", "audio", "media"),
    },
    {
        "id": "blood:status",
        "kind": "blood",
        "inputs": ("repo_root",),
        "outputs": ("status_report",),
        "description": "Inspect live repository, fleet, and organism health status.",
        "command": "fractalpus status --json",
        "tags": ("blood", "status", "health", "pulse"),
    },
    {
        "id": "blood:bus",
        "kind": "blood",
        "inputs": ("message", "recipient"),
        "outputs": ("bus_receipt",),
        "description": "Dispatch or inspect Fractalpus agent bus messages and receipts.",
        "command": "fractalpus bus",
        "tags": ("blood", "bus", "dispatch", "coordination"),
    },
    {
        "id": "blood:architect",
        "kind": "blood",
        "inputs": ("goal", "context"),
        "outputs": ("architecture_plan",),
        "description": "Synthesize architecture plans and cellular extension blueprints.",
        "command": "fractalpus architect",
        "tags": ("blood", "architect", "design", "plan"),
    },
    {
        "id": "blood:doctor",
        "kind": "blood",
        "inputs": ("repo_root",),
        "outputs": ("doctor_report",),
        "description": "Run local organism diagnostics and invariant checks.",
        "command": "fractalpus doctor --json",
        "tags": ("blood", "doctor", "verify", "diagnostics"),
    },
)

_BUILTIN_COGNITIVE_PORTALS: tuple[dict[str, Any], ...] = (
    {
        "id": "portal:embedded_s2",
        "kind": "embedded_s2",
        "inputs": ("prompt", "context"),
        "outputs": ("structured_json",),
        "description": "Structured JSON reasoning portal (System-2 fail-open).",
        "command": "",
        "tags": ("s2", "reasoning", "json", "synthesis", "deepseek"),
    },
    {
        "id": "portal:jev_s1",
        "kind": "jev_s1",
        "inputs": ("candidate", "rubric"),
        "outputs": ("verdict",),
        "description": "Calibrated System-1 appraisal and branching gate (Jev S1).",
        "command": "",
        "tags": ("s1", "jev", "appraisal", "gate", "verify", "branch"),
    },
)


class PortalValidationError(ValueError):
    """Raised when a ``PortalCompositionV1`` fails Gear-0 (S0) static validation."""


@dataclass(frozen=True)
class PortalVerbSpec:
    """Self-registering specification for a cross-organ portal verb."""

    verb_id: str
    handler: Callable[..., Any]
    kind: str = "blood"
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ("result",)
    description: str = ""
    command: str = ""
    tags: tuple[str, ...] = ()
    healthy: bool = True

    def __post_init__(self) -> None:
        if not self.verb_id or not isinstance(self.verb_id, str):
            raise ValueError(
                f"PortalVerbSpec.verb_id must be a non-empty string, got {self.verb_id!r}"
            )
        if not callable(self.handler):
            raise ValueError(
                f"PortalVerbSpec.handler must be callable for verb {self.verb_id!r}"
            )
        if self.kind not in PORTAL_CATALOG_KINDS:
            raise ValueError(
                f"PortalVerbSpec.kind must be one of {sorted(PORTAL_CATALOG_KINDS)}, got {self.kind!r}"
            )

    def to_portal_node(self) -> PortalNode:
        """Convert this verb spec into a discoverable ``PortalNode``."""
        return PortalNode(
            id=self.verb_id,
            kind=self.kind,
            inputs=tuple(self.inputs),
            outputs=tuple(self.outputs),
            description=self.description,
            healthy=self.healthy,
            command=self.command,
            tags=tuple(self.tags),
        )


_PORTAL_VERB_REGISTRY: dict[str, PortalVerbSpec] = {}


def register_portal_verb(
    verb_id: str,
    handler: Callable[..., Any],
    *,
    kind: str = "blood",
    inputs: Sequence[str] = (),
    outputs: Sequence[str] = ("result",),
    description: str = "",
    command: str = "",
    tags: Sequence[str] = (),
    healthy: bool = True,
    overwrite: bool = True,
) -> PortalVerbSpec:
    """Register a portal verb dynamically with no static organ-id cap."""
    if not overwrite and verb_id in _PORTAL_VERB_REGISTRY:
        raise ValueError(f"Portal verb {verb_id!r} is already registered")
    spec = PortalVerbSpec(
        verb_id=verb_id,
        handler=handler,
        kind=kind,
        inputs=tuple(str(x) for x in inputs),
        outputs=tuple(str(x) for x in outputs),
        description=str(description),
        command=str(command),
        tags=tuple(str(x) for x in tags),
        healthy=bool(healthy),
    )
    _PORTAL_VERB_REGISTRY[verb_id] = spec
    return spec


def list_registered_portal_verbs() -> list[PortalVerbSpec]:
    """Return all dynamically registered portal verbs sorted by ``verb_id``."""
    return sorted(_PORTAL_VERB_REGISTRY.values(), key=lambda s: s.verb_id)


def get_portal_verb_spec(verb_id: str) -> PortalVerbSpec | None:
    """Look up the ``PortalVerbSpec`` for ``verb_id``, or ``None`` if absent."""
    return _PORTAL_VERB_REGISTRY.get(verb_id)


def get_portal_verb_handler(verb_id: str) -> Callable[..., Any] | None:
    """Look up the callable handler for ``verb_id``, or ``None`` if absent."""
    spec = _PORTAL_VERB_REGISTRY.get(verb_id)
    return spec.handler if spec is not None else None


def _lazy_ghost_hands_browse_swarm(
    params: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    from fractalpus.cul.ghost_hands import GhostHands

    merged = {**dict(params or {}), **kwargs}
    gh = GhostHands(merged["config"]) if "config" in merged else GhostHands()
    targets = merged.get(
        "targets_or_query",
        merged.get("targets", merged.get("urls", merged.get("query", ()))),
    )
    return gh.browse_swarm(
        targets,
        max_tabs=merged.get("max_tabs"),
        mode=merged.get("mode"),
        action=str(merged.get("action", "browse")),
        context=context,
        transport=merged.get("transport"),
    )


def _lazy_ghost_hands_computer_do(
    params: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    from fractalpus.cul.ghost_hands import GhostHands

    merged = {**dict(params or {}), **kwargs}
    gh = GhostHands(merged["config"]) if "config" in merged else GhostHands()
    app_or_hwnd = merged.get("app_or_hwnd", merged.get("app", merged.get("target", "")))
    actions = merged.get("actions", ())
    return gh.computer_do(
        app_or_hwnd,
        actions,
        desktop_tier=merged.get("desktop_tier"),
        zero_axtree=bool(merged.get("zero_axtree", False)),
        pixel_only=bool(merged.get("pixel_only", False)),
        image=merged.get("image"),
        context=context,
        backend=merged.get("backend"),
    )


def _lazy_ghost_hands_visual_qa(
    params: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    from fractalpus.cul.ghost_hands import GhostHands

    merged = {**dict(params or {}), **kwargs}
    gh = GhostHands(merged["config"]) if "config" in merged else GhostHands()
    visual_qa_fn = getattr(gh, "visual_qa", None)
    if callable(visual_qa_fn):
        return visual_qa_fn(params=merged, context=context)
    return {
        "verb_id": "ghost_hands:visual_qa",
        "status": "checked",
        "ghost_hands_status": gh.status(),
        "params": merged,
        "context": dict(context or {}),
    }


def _lazy_sovereign_hyper_squad(
    params: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner

    merged = {**dict(params or {}), **kwargs}
    runner_keys = (
        "endpoint",
        "model",
        "api_key",
        "daily_budget_usd",
        "auto_provider_routing",
        "redact_egress",
        "timeout_seconds",
        "max_retries",
        "jev_aggregator_fn",
        "budget_hook",
    )
    runner_kwargs = {k: merged[k] for k in runner_keys if k in merged}
    runner = HyperSquadRunner(**runner_kwargs)
    tasks = merged.get("tasks", ())
    run_keys = ("client_fn", "sleep_fn", "os_cpu_count", "available_ram_mb")
    run_kwargs = {k: merged[k] for k in run_keys if k in merged}
    if context is not None and "context" in merged:
        run_kwargs.setdefault("context", context)
    return runner.run(tasks, **run_kwargs)


def _register_builtin_cross_organ_verbs() -> None:
    register_portal_verb(
        "ghost_hands:browse_swarm",
        _lazy_ghost_hands_browse_swarm,
        kind="blood",
        inputs=("targets_or_query", "max_tabs", "mode", "context"),
        outputs=("result",),
        description="Execute a policy-gated parallel browser swarm via GhostHands.",
        command="fractalpus cul browse-swarm",
        tags=("ghost_hands", "browser", "swarm", "cul"),
    )
    register_portal_verb(
        "ghost_hands:computer_do",
        _lazy_ghost_hands_computer_do,
        kind="blood",
        inputs=("app_or_hwnd", "actions", "desktop_tier", "context"),
        outputs=("result",),
        description="Operate desktop applications via GhostHands keyboard/mouse and vision cascade.",
        command="fractalpus cul computer-do",
        tags=("ghost_hands", "desktop", "computer", "cul"),
    )
    register_portal_verb(
        "ghost_hands:visual_qa",
        _lazy_ghost_hands_visual_qa,
        kind="blood",
        inputs=("target", "assertions", "context"),
        outputs=("result",),
        description="Run visual QA checks via GhostHands.",
        command="fractalpus cul visual-qa",
        tags=("ghost_hands", "visual", "qa", "cul"),
    )
    register_portal_verb(
        "sovereign:hyper_squad",
        _lazy_sovereign_hyper_squad,
        kind="blood",
        inputs=("tasks", "model", "daily_budget_usd"),
        outputs=("result",),
        description="Run a hyper-parallel ephemeral micro-mind squad via HyperSquadRunner.",
        command="fractalpus sovereign hyper-squad",
        tags=("sovereign", "hyper_squad", "parallel", "minds"),
    )


_register_builtin_cross_organ_verbs()


@dataclass(frozen=True)
class PortalNode:
    """Discoverable capability node in the Auto-Composer portal catalog."""

    id: str
    kind: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ("result",)
    description: str = ""
    healthy: bool = True
    command: str = ""
    tags: tuple[str, ...] = ()
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError(f"PortalNode.id must be a non-empty string, got {self.id!r}")
        if self.kind not in PORTAL_CATALOG_KINDS:
            raise ValueError(
                f"PortalNode.kind must be one of {sorted(PORTAL_CATALOG_KINDS)}, got {self.kind!r}"
            )
        if not self.content_hash:
            digest = canonical_hash(
                {
                    "id": self.id,
                    "kind": self.kind,
                    "command": self.command,
                    "description": self.description,
                }
            )
            object.__setattr__(self, "content_hash", digest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "description": self.description,
            "healthy": self.healthy,
            "command": self.command,
            "tags": list(self.tags),
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortalNode:
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            inputs=tuple(str(x) for x in data.get("inputs", ())),
            outputs=tuple(str(x) for x in data.get("outputs", ("result",))),
            description=str(data.get("description", "")),
            healthy=bool(data.get("healthy", True)),
            command=str(data.get("command", "")),
            tags=tuple(str(x) for x in data.get("tags", ())),
            content_hash=str(data.get("content_hash", "")),
        )


@dataclass(frozen=True)
class PortalCompositionNode:
    """A single node inside a ``PortalCompositionV1`` DAG."""

    id: str
    kind: str
    target_id: str
    input_bindings: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    output_key: str = "result"
    fallback_node: str | None = None
    needs_synthesis: bool = False
    spec: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "target_id": self.target_id,
            "input_bindings": copy.deepcopy(self.input_bindings),
            "depends_on": list(self.depends_on),
            "output_key": self.output_key,
            "fallback_node": self.fallback_node,
            "needs_synthesis": self.needs_synthesis,
            "spec": copy.deepcopy(self.spec),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortalCompositionNode:
        fallback = data.get("fallback_node")
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            target_id=str(data.get("target_id", "")),
            input_bindings=copy.deepcopy(dict(data.get("input_bindings", {}) or {})),
            depends_on=tuple(str(d) for d in (data.get("depends_on", ()) or ())),
            output_key=str(data.get("output_key", "result")),
            fallback_node=str(fallback) if fallback is not None and str(fallback) else None,
            needs_synthesis=bool(data.get("needs_synthesis", False)),
            spec=copy.deepcopy(dict(data.get("spec", {}) or {})),
        )


@dataclass(frozen=True)
class PortalCompositionV1:
    """Structured recursive portal composition graph."""

    composition_id: str
    goal: str
    nodes: tuple[PortalCompositionNode, ...]
    schema_version: str = PORTAL_SCHEMA_VERSION
    topo_order: tuple[str, ...] = ()
    composition_depth: int = 1
    lineage: dict[str, Any] = field(default_factory=dict)
    jev_appraisal: dict[str, Any] | None = None
    decision_points: tuple[dict[str, Any], ...] = ()
    compression_estimate: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "composition_id": self.composition_id,
            "goal": self.goal,
            "nodes": [n.to_dict() for n in self.nodes],
            "topo_order": list(self.topo_order),
            "composition_depth": self.composition_depth,
            "lineage": copy.deepcopy(self.lineage),
            "jev_appraisal": copy.deepcopy(self.jev_appraisal),
            "decision_points": copy.deepcopy(list(self.decision_points)),
            "compression_estimate": copy.deepcopy(self.compression_estimate),
            "metadata": copy.deepcopy(self.metadata),
        }

    def canonical_hash(self) -> str:
        return canonical_hash(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortalCompositionV1:
        raw_nodes = data.get("nodes", ()) or ()
        nodes = tuple(
            n if isinstance(n, PortalCompositionNode) else PortalCompositionNode.from_dict(n)
            for n in raw_nodes
        )
        raw_dp = data.get("decision_points", ()) or ()
        return cls(
            composition_id=str(data.get("composition_id", "")),
            goal=str(data.get("goal", "")),
            nodes=nodes,
            schema_version=str(data.get("schema_version", PORTAL_SCHEMA_VERSION)),
            topo_order=tuple(str(x) for x in (data.get("topo_order", ()) or ())),
            composition_depth=int(data.get("composition_depth", 1)),
            lineage=copy.deepcopy(dict(data.get("lineage", {}) or {})),
            jev_appraisal=(
                copy.deepcopy(dict(data["jev_appraisal"]))
                if isinstance(data.get("jev_appraisal"), Mapping)
                else None
            ),
            decision_points=tuple(copy.deepcopy(dict(dp)) for dp in raw_dp if isinstance(dp, Mapping)),
            compression_estimate=copy.deepcopy(dict(data.get("compression_estimate", {}) or {})),
            metadata=copy.deepcopy(dict(data.get("metadata", {}) or {})),
        )


@dataclass(frozen=True)
class PortalValidationReport:
    """Result of Gear-0 (S0) static validation."""

    valid: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    topo_order: tuple[str, ...]
    composition_depth: int
    visited_targets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "topo_order": list(self.topo_order),
            "composition_depth": self.composition_depth,
            "visited_targets": list(self.visited_targets),
        }


# ---------------------------------------------------------------------------
# 1. Portal Capability Discovery
# ---------------------------------------------------------------------------


def _slugify(text: str, *, default: str = "portal-plan") -> str:
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return default
    return "-".join(tokens[:6])[:64]


def _load_smartscripts_from_index(repo_root: Path) -> list[PortalNode]:
    nodes: list[PortalNode] = []
    index_path = repo_root / ".ops" / "smartscripts" / "capability_index.json"
    if not index_path.is_file():
        return nodes
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return nodes

    scripts = payload.get("scripts", []) if isinstance(payload, Mapping) else []
    if not isinstance(scripts, list):
        return nodes

    for entry in scripts:
        if not isinstance(entry, Mapping):
            continue
        sid = str(entry.get("id") or entry.get("name") or "").strip()
        if not sid:
            continue
        health_raw = str(entry.get("health_state") or entry.get("health") or "healthy").lower()
        healthy = health_raw in {"healthy", "active", "ok", "ready"}
        tags = tuple(str(t) for t in (entry.get("tags") or ()) if str(t).strip())
        nodes.append(
            PortalNode(
                id=sid,
                kind="smartscript",
                inputs=("context",),
                outputs=("stdout", "exit_code", "result"),
                description=str(entry.get("description") or entry.get("workflow_name") or sid),
                healthy=healthy,
                command=str(entry.get("command") or f"fractalpus smartscripts run {sid}"),
                tags=tags,
            )
        )
    return nodes


def _load_graduated_portals(repo_root: Path) -> list[PortalNode]:
    nodes: list[PortalNode] = []
    store_dir = repo_root / ".ops" / "smartscripts"
    if not store_dir.is_dir():
        return nodes
    for path in sorted(store_dir.glob("*.portal.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        comp = data.get("composition", data)
        if not isinstance(comp, Mapping):
            continue
        cid = str(comp.get("composition_id") or path.stem.removesuffix(".portal")).strip()
        if not cid:
            continue
        goal = str(comp.get("goal") or f"Graduated portal {cid}")
        content_hash = str(data.get("content_sha256") or "")
        nodes.append(
            PortalNode(
                id=cid,
                kind="smartscript",
                inputs=("context",),
                outputs=("result",),
                description=goal,
                healthy=True,
                command=f"fractalpus compose verify --input {path.name}",
                tags=("portal", "smartscript", "graduated"),
                content_hash=content_hash,
            )
        )
    return nodes


def _load_cli_cells() -> list[PortalNode]:
    nodes: list[PortalNode] = []
    try:
        import fractalpus.commands as commands_mod

        discover_fn = getattr(commands_mod, "discover_commands", None)
        if callable(discover_fn):
            discover_fn()
        reg_fn = getattr(commands_mod, "get_command_registry", None) or getattr(
            commands_mod, "get_registry", None
        )
        registry = reg_fn() if callable(reg_fn) else {}
    except Exception:
        return nodes

    for name in sorted(registry.keys()):
        spec = registry[name]
        cmd_name = str(getattr(spec, "name", name)).strip()
        if not cmd_name:
            continue
        help_text = str(getattr(spec, "help", "") or f"CLI command: fractalpus {cmd_name}")
        group = str(getattr(spec, "group", "") or "cli")
        tags = tuple(dict.fromkeys(("cli", group, cmd_name)))
        nodes.append(
            PortalNode(
                id=f"cli:{cmd_name}",
                kind="cli",
                inputs=("args",),
                outputs=("stdout", "exit_code"),
                description=help_text,
                healthy=True,
                command=f"fractalpus {cmd_name}",
                tags=tags,
            )
        )
    return nodes


def discover_portal_catalog(repo_root: str | Path | None = None) -> list[PortalNode]:
    """Discover SmartScripts, graduated portals, CLI cells, Blood verbs, skills-mesh, and cognitive portals."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    by_id: dict[str, PortalNode] = {}

    for node in _load_smartscripts_from_index(root):
        by_id[node.id] = node

    for node in _load_graduated_portals(root):
        by_id.setdefault(node.id, node)

    for raw in _NATIVE_BLOOD_VERBS:
        node = PortalNode.from_dict(raw)
        by_id.setdefault(node.id, node)

    for spec in list_registered_portal_verbs():
        by_id.setdefault(spec.verb_id, spec.to_portal_node())

    for node in _load_cli_cells():
        by_id.setdefault(node.id, node)

    for raw in _BUILTIN_COGNITIVE_PORTALS:
        node = PortalNode.from_dict(raw)
        by_id.setdefault(node.id, node)

    try:
        from fractalpus.skills_mesh.skill_portals import project_capability_portals

        for node in project_capability_portals(root):
            by_id.setdefault(node.id, node)
    except Exception:
        pass

    return sorted(by_id.values(), key=lambda n: (n.kind, n.id))


def _normalize_phrase(text: str) -> str:
    """Normalize hyphens, underscores, colons, and slashes into single spaces."""
    return " ".join(re.sub(r"[-_:/]+", " ", text.lower()).split())


def _node_bare_name(node: PortalNode) -> str:
    """Return the normalized bare name of a portal node (stripping kind prefix like 'cli:')."""
    raw = node.id.split(":", 1)[1] if ":" in node.id else node.id
    return _normalize_phrase(raw)


def _distinctive_tokens(text: str) -> set[str]:
    return {
        t
        for t in _TOKEN_RE.findall(text.lower())
        if len(t) >= 2 and t not in _CLAUSE_STOPWORDS
    }


def _phrase_in_query(phrase: str, normalized_query: str) -> bool:
    if not phrase or not normalized_query:
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", normalized_query))


def _score_node_for_query(node: PortalNode, query: str) -> tuple[int, int, int, int, str]:
    """Return sortable score tuple (lower is better) for matching ``node`` to ``query``."""
    kind_boost = {"smartscript": 3, "blood": 2, "cli": 1, "embedded_s2": 1, "jev_s1": 1}
    norm_query = _normalize_phrase(query)
    q_tokens = _distinctive_tokens(query)
    if not q_tokens:
        return (0, 0, 0, -kind_boost.get(node.kind, 0), node.id)

    bare_name = _node_bare_name(node)
    bare_tokens = _distinctive_tokens(bare_name)
    exact_hit = 0
    if bare_name and _phrase_in_query(bare_name, norm_query):
        # Reward exact compound matches (e.g. "release-train" / "contradiction scan") strongly.
        exact_hit = 10 + (5 * len(bare_tokens)) if len(bare_tokens) >= 2 else 6

    id_overlap = len(q_tokens & bare_tokens)
    haystack = " ".join(
        [node.id, node.description, " ".join(node.tags), node.command]
    ).lower()
    h_tokens = _distinctive_tokens(haystack)
    overlap = len(q_tokens & h_tokens)
    return (-exact_hit, -id_overlap, -overlap, -kind_boost.get(node.kind, 0), node.id)


def search_portal_catalog(
    catalog: Sequence[PortalNode],
    query: str,
    *,
    top_k: int = 12,
    healthy_only: bool = True,
) -> list[PortalNode]:
    """Score and return top-K portal nodes matching ``query``."""
    scored: list[tuple[tuple[int, int, int, int, str], PortalNode]] = []
    for node in catalog:
        if healthy_only and not node.healthy:
            continue
        scored.append((_score_node_for_query(node, query), node))

    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored[: max(1, top_k)]]


# ---------------------------------------------------------------------------
# 2. Gear 0 — Blood / Stdlib S0 Fail-Closed Validator
# ---------------------------------------------------------------------------


def _normalize_token(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")


def _scan_g9_timers(node_id: str, value: Any, errors: list[str], *, path: str = "") -> None:
    if isinstance(value, Mapping):
        for k, v in value.items():
            norm_k = _normalize_token(str(k))
            if norm_k in _G9_BANNED_TOKENS:
                errors.append(
                    f"G9 violation on node '{node_id}': banned timer/cron key '{path}{k}'"
                )
            _scan_g9_timers(node_id, v, errors, path=f"{path}{k}.")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_g9_timers(node_id, item, errors, path=f"{path}[{idx}].")
    elif isinstance(value, str):
        norm_v = _normalize_token(value)
        if any(
            tok == norm_v or f"{tok}_" in norm_v or f"_{tok}" in norm_v
            for tok in ("cron", "timer", "wall_clock", "timeout_poll", "poll_timer", "heartbeat")
        ):
            errors.append(
                f"G9 violation on node '{node_id}': banned timer/cron token in '{path.rstrip('.')}'"
            )


def _scan_secrets(value: Any, errors: list[str], *, path: str = "plan") -> None:
    if isinstance(value, Mapping):
        for k, v in value.items():
            _scan_secrets(v, errors, path=f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_secrets(item, errors, path=f"{path}[{idx}]")
    elif isinstance(value, str):
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(value):
                errors.append(f"Secret-leak violation ({label}) detected at '{path}'")


def _collect_ancestors(
    node_id: str, by_id: Mapping[str, PortalCompositionNode]
) -> set[str]:
    ancestors: set[str] = set()
    stack = list(by_id[node_id].depends_on)
    while stack:
        cur = stack.pop()
        if cur in ancestors or cur not in by_id:
            continue
        ancestors.add(cur)
        stack.extend(by_id[cur].depends_on)
    return ancestors


def validate_portal_plan(
    plan: PortalCompositionV1 | Mapping[str, Any],
    catalog: Sequence[PortalNode] | None = None,
    *,
    visited_stack: Sequence[str] | None = None,
    raise_on_error: bool = False,
) -> PortalValidationReport:
    """Fail-closed Gear-0 (S0) static validator for ``PortalCompositionV1``."""
    comp = plan if isinstance(plan, PortalCompositionV1) else PortalCompositionV1.from_dict(plan)
    errors: list[str] = []
    warnings: list[str] = []

    if not comp.composition_id or not _SAFE_ID_RE.match(comp.composition_id):
        errors.append(
            f"Invalid composition_id {comp.composition_id!r}; must match {_SAFE_ID_RE.pattern}"
        )
    if not comp.nodes:
        errors.append("PortalCompositionV1 must contain at least one node")

    stack_tuple = tuple(visited_stack or ())
    if comp.composition_id in stack_tuple:
        errors.append(
            f"Recursive composition cycle detected: '{comp.composition_id}' already in visited_stack {list(stack_tuple)}"
        )

    catalog_by_id: dict[str, PortalNode] = {n.id: n for n in (catalog or ())}
    by_id: dict[str, PortalCompositionNode] = {}
    visited_targets: list[str] = []

    for node in comp.nodes:
        if not node.id or not _SAFE_ID_RE.match(node.id):
            errors.append(f"Invalid node id {node.id!r}")
        if node.id in by_id:
            errors.append(f"Duplicate node id '{node.id}'")
        by_id[node.id] = node

        if node.kind not in PORTAL_NODE_KINDS:
            errors.append(
                f"Node '{node.id}': unsupported kind {node.kind!r}; expected one of {sorted(PORTAL_NODE_KINDS)}"
            )

        if node.target_id:
            visited_targets.append(node.target_id)
            if node.target_id == comp.composition_id or node.target_id in stack_tuple:
                errors.append(
                    f"Recursive portal cycle on node '{node.id}': target '{node.target_id}' is an active ancestor"
                )

        # Target existence & health check (when catalog is provided)
        if catalog is not None and node.kind in {"call", "det"}:
            if not node.target_id:
                if not node.needs_synthesis:
                    errors.append(
                        f"Node '{node.id}' ({node.kind}) missing target_id (set needs_synthesis=True if unbuilt)"
                    )
            else:
                cat_node = catalog_by_id.get(node.target_id)
                if cat_node is None:
                    if not node.needs_synthesis:
                        errors.append(
                            f"Node '{node.id}': unknown target_id '{node.target_id}' not in portal catalog"
                        )
                    else:
                        warnings.append(
                            f"Node '{node.id}': target_id '{node.target_id}' flagged needs_synthesis=True"
                        )
                elif not cat_node.healthy and not node.needs_synthesis:
                    errors.append(
                        f"Node '{node.id}': unhealthy target_id '{node.target_id}' cannot be composed"
                    )

        # G9 timer/cron check
        _scan_g9_timers(node.id, node.spec, errors, path="spec.")
        _scan_g9_timers(node.id, node.input_bindings, errors, path="input_bindings.")
        if _normalize_token(node.target_id) in _G9_BANNED_TOKENS:
            errors.append(f"G9 violation on node '{node.id}': banned target_id '{node.target_id}'")

        # Secret-leak check
        _scan_secrets(node.to_dict(), errors, path=f"nodes.{node.id}")

    _scan_secrets(comp.goal, errors, path="goal")
    _scan_secrets(comp.metadata, errors, path="metadata")

    # Dependency & cycle check via graphlib.TopologicalSorter
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for node in comp.nodes:
        for dep in node.depends_on:
            if dep not in by_id:
                errors.append(f"Node '{node.id}' depends on unknown node '{dep}'")
        if node.fallback_node is not None:
            if node.fallback_node == node.id:
                errors.append(f"Node '{node.id}' cannot reference itself as fallback_node")
            elif node.fallback_node not in by_id:
                errors.append(
                    f"Node '{node.id}' references unknown fallback_node '{node.fallback_node}'"
                )
        sorter.add(node.id, *[d for d in node.depends_on if d in by_id])

    topo_order: tuple[str, ...] = ()
    try:
        topo_order = tuple(sorter.static_order())
    except graphlib.CycleError as exc:
        errors.append(f"DAG cycle detected: {exc}")

    # Input/output key wiring continuity check
    if not errors or topo_order:
        for node in comp.nodes:
            ancestors = _collect_ancestors(node.id, by_id) if node.id in by_id else set()
            for bind_key, bind_val in node.input_bindings.items():
                if not isinstance(bind_val, str):
                    continue
                m = _BINDING_REF_RE.match(bind_val.strip())
                if not m:
                    continue
                src_node_id = m.group(1) or m.group(3)
                src_out_key = m.group(2) or m.group(4)
                if src_node_id not in by_id:
                    errors.append(
                        f"Wiring error on node '{node.id}.{bind_key}': unknown upstream node '{src_node_id}'"
                    )
                elif src_node_id not in ancestors:
                    errors.append(
                        f"Wiring error on node '{node.id}.{bind_key}': upstream node '{src_node_id}' is not in depends_on lineage"
                    )
                else:
                    src_node = by_id[src_node_id]
                    if src_out_key != src_node.output_key:
                        errors.append(
                            f"Wiring error on node '{node.id}.{bind_key}': expected output_key '{src_node.output_key}' from '{src_node_id}', got '{src_out_key}'"
                        )

    depth = len(stack_tuple) + 1
    report = PortalValidationReport(
        valid=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        topo_order=topo_order,
        composition_depth=depth,
        visited_targets=tuple(dict.fromkeys(visited_targets)),
    )
    if raise_on_error and not report.valid:
        raise PortalValidationError("; ".join(report.errors))
    return report


# ---------------------------------------------------------------------------
# 3. Gear 2A (S2) + Gear 1 (Jev S1) + Gear 0 (S0) Synthesizer
# ---------------------------------------------------------------------------


_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|\bthen\b)\s*", re.IGNORECASE)
_CLAUSE_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "for",
        "of",
        "in",
        "on",
        "with",
        "by",
        "from",
        "run",
        "do",
        "make",
        "get",
        "use",
        "my",
        "our",
        "all",
        "it",
        "is",
        "be",
        "into",
        "as",
        "at",
    }
)


def _split_goal_clauses(goal: str) -> list[str]:
    """Split a multi-clause goal on ',', ';', 'and', 'then' into meaningful clauses."""
    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(goal.strip()) if c.strip()]
    return raw_clauses or ([goal.strip()] if goal.strip() else [])


def _clause_meaningful_tokens(clause: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(clause.lower()) if len(t) >= 2 and t not in _CLAUSE_STOPWORDS}


def _node_token_set(node: PortalNode) -> set[str]:
    haystack = " ".join([node.id, node.description, " ".join(node.tags), node.command]).lower()
    return _distinctive_tokens(haystack)


def _match_best_node_for_clause(
    clause: str,
    catalog: Sequence[PortalNode],
) -> PortalNode | None:
    """Return the best healthy actionable node matching ``clause``, or ``None``."""
    c_tokens = _clause_meaningful_tokens(clause)
    if not c_tokens:
        return None
    norm_clause = _normalize_phrase(clause)
    candidates: list[tuple[tuple[int, int, int, int, str], PortalNode]] = []
    for node in catalog:
        if not node.healthy or node.kind not in {"smartscript", "blood", "cli"}:
            continue
        bare_name = _node_bare_name(node)
        exact_hit = bool(bare_name and _phrase_in_query(bare_name, norm_clause))
        if not exact_hit and not (c_tokens & _node_token_set(node)):
            continue
        candidates.append((_score_node_for_query(node, clause), node))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _find_unmet_clauses(
    goal: str,
    catalog: Sequence[PortalNode],
    *,
    matched_ids: set[str] | None = None,
) -> list[str]:
    """Return goal clauses with zero meaningful token overlap against healthy matched catalog nodes."""
    healthy_actionable = [
        n
        for n in catalog
        if n.healthy
        and n.kind in {"smartscript", "blood", "cli"}
        and (matched_ids is None or n.id in matched_ids)
    ]
    node_info = [(_node_bare_name(n), _node_token_set(n)) for n in healthy_actionable]
    unmet: list[str] = []
    for clause in _split_goal_clauses(goal):
        c_tokens = _clause_meaningful_tokens(clause)
        if not c_tokens:
            continue
        norm_clause = _normalize_phrase(clause)
        if not any(
            (bare and _phrase_in_query(bare, norm_clause)) or bool(c_tokens & nt)
            for bare, nt in node_info
        ):
            unmet.append(clause)
    return unmet


def _deterministic_portal_fallback(
    goal: str,
    top_catalog: Sequence[PortalNode],
    composition_id: str,
) -> PortalCompositionV1:
    """Offline/unconfigured deterministic topological portal synthesizer."""
    actionable = [
        n for n in top_catalog if n.healthy and n.kind in {"smartscript", "blood", "cli"}
    ]
    # Prefer per-clause best matches so compound hyphenated CLI capabilities
    # (e.g. cli:release-train, cli:contradiction-scan) are selected directly.
    selected: list[PortalNode] = []
    selected_ids: set[str] = set()
    for clause in _split_goal_clauses(goal):
        best = _match_best_node_for_clause(clause, actionable)
        if best is not None and best.id not in selected_ids:
            selected.append(best)
            selected_ids.add(best.id)
    if not selected and actionable:
        selected.append(actionable[0])
        selected_ids.add(actionable[0].id)

    nodes: list[PortalCompositionNode] = []

    if selected:
        first = selected[0]
        first_kind = "call" if first.kind == "smartscript" else "det"
        nodes.append(
            PortalCompositionNode(
                id="portal_entry",
                kind=first_kind,
                target_id=first.id,
                input_bindings={"goal": goal},
                depends_on=(),
                output_key="entry_output",
                spec={"command": first.command} if first.command else {},
            )
        )
        upstream_id = "portal_entry"
        upstream_out = "entry_output"
    else:
        nodes.append(
            PortalCompositionNode(
                id="portal_entry",
                kind="det",
                target_id="portal:synthesize_entry",
                input_bindings={"goal": goal},
                depends_on=(),
                output_key="entry_output",
                needs_synthesis=True,
                spec={"command": "echo portal_entry"},
            )
        )
        upstream_id = "portal_entry"
        upstream_out = "entry_output"

    # Gear 2A embedded_s2 reasoning portal
    nodes.append(
        PortalCompositionNode(
            id="s2_reason",
            kind="embedded_s2",
            target_id="portal:embedded_s2",
            input_bindings={"context": f"${upstream_id}.{upstream_out}", "goal": goal},
            depends_on=(upstream_id,),
            output_key="structured_plan",
            spec={"structured_output": "json"},
        )
    )

    # Gear 1 jev_s1 calibrated gate portal
    nodes.append(
        PortalCompositionNode(
            id="jev_gate",
            kind="jev_s1",
            target_id="portal:jev_s1",
            input_bindings={"candidate": "$s2_reason.structured_plan"},
            depends_on=("s2_reason",),
            output_key="verdict",
            spec={"wire_type": "choice", "choices": ["proceed", "revise", "hold"]},
        )
    )

    # Downstream SmartScript / Blood / CLI portals for remaining matched clauses
    for idx, extra_node in enumerate(selected[1:], start=1):
        extra_kind = "call" if extra_node.kind == "smartscript" else "det"
        follow_id = "portal_follow" if idx == 1 else f"portal_follow_{idx}"
        out_key = "final_output" if idx == 1 else f"final_output_{idx}"
        nodes.append(
            PortalCompositionNode(
                id=follow_id,
                kind=extra_kind,
                target_id=extra_node.id,
                input_bindings={
                    "plan": "$s2_reason.structured_plan",
                    "gate_verdict": "$jev_gate.verdict",
                },
                depends_on=("s2_reason", "jev_gate"),
                output_key=out_key,
                spec={"command": extra_node.command} if extra_node.command else {},
            )
        )

    # Clause-level gap check: emit explicit needs_synthesis=True nodes for unmet clauses
    matched_ids = {n.target_id for n in nodes if n.kind in {"call", "det"} and not n.needs_synthesis}
    unmet_clauses = _find_unmet_clauses(goal, actionable, matched_ids=matched_ids)
    for idx, clause in enumerate(unmet_clauses, start=1):
        synth_slug = _slugify(clause, default=f"missing-{idx}")
        nodes.append(
            PortalCompositionNode(
                id=f"synth_gap_{idx}",
                kind="det",
                target_id=f"portal:synthesize_{synth_slug}",
                input_bindings={
                    "plan": "$s2_reason.structured_plan",
                    "gate_verdict": "$jev_gate.verdict",
                    "unmet_clause": clause,
                },
                depends_on=("s2_reason", "jev_gate"),
                output_key=f"synth_output_{idx}",
                needs_synthesis=True,
                spec={"command": f"echo synthesize_{synth_slug}", "unmet_clause": clause},
            )
        )

    return PortalCompositionV1(
        composition_id=composition_id,
        goal=goal,
        nodes=tuple(nodes),
        metadata={
            "synthesizer": "deterministic_fallback",
            "unmet_clauses": unmet_clauses,
        },
    )


def _default_jev_appraisal(
    plan: PortalCompositionV1,
    catalog: Sequence[PortalNode] | None = None,
) -> dict[str, Any]:
    kinds = {n.kind for n in plan.nodes}
    reused = [n.target_id for n in plan.nodes if n.kind in {"call", "det"} and not n.needs_synthesis]
    has_gate = "jev_s1" in kinds or "branch" in kinds
    reuse_score = round(len(reused) / max(1, len(plan.nodes)), 3)
    has_synthesis_gap = any(n.needs_synthesis for n in plan.nodes)

    unmet_clauses: list[str] = []
    if catalog is not None:
        unmet_clauses = _find_unmet_clauses(plan.goal, catalog, matched_ids=set(reused))
    elif isinstance(plan.metadata.get("unmet_clauses"), list):
        unmet_clauses = [str(c) for c in plan.metadata["unmet_clauses"]]

    covers_goal = (
        len(plan.nodes) >= 1
        and bool(plan.goal.strip())
        and not has_synthesis_gap
        and len(unmet_clauses) == 0
    )
    verdict = "hold" if (not covers_goal or not has_gate) else "proceed"
    return {
        "source": "deterministic_fallback",
        "covers_goal": covers_goal,
        "unmet_clauses": unmet_clauses,
        "unnecessary_complexity": len(plan.nodes) > 12,
        "missing_safety_gate": not has_gate,
        "portal_reuse_score": reuse_score,
        "verdict": verdict,
    }


def _extract_decision_points(nodes: Sequence[PortalCompositionNode]) -> tuple[dict[str, Any], ...]:
    """Preserve 'Where to Taste the Sauce' judgment/reasoning points vs invariant Blood S0 steps."""
    points: list[dict[str, Any]] = []
    for node in nodes:
        if node.kind == "jev_s1":
            points.append(
                {
                    "node_id": node.id,
                    "kind": "jev_s1",
                    "role": "calibrated_judgment",
                    "target_id": node.target_id,
                    "output_key": node.output_key,
                    "preserve_intelligence": True,
                }
            )
        elif node.kind == "embedded_s2":
            points.append(
                {
                    "node_id": node.id,
                    "kind": "embedded_s2",
                    "role": "structured_reasoning",
                    "target_id": node.target_id,
                    "output_key": node.output_key,
                    "preserve_intelligence": True,
                }
            )
    return tuple(points)


def _estimate_compression(
    nodes: Sequence[PortalCompositionNode],
    *,
    source_tokens_est: int | None = None,
) -> dict[str, Any]:
    """Estimate 'Expensive Success' token compression ratio for a composed portal."""
    blood_s0_count = sum(1 for n in nodes if n.kind in {"call", "det", "branch"})
    jev_s1_count = sum(1 for n in nodes if n.kind == "jev_s1")
    s2_count = sum(1 for n in nodes if n.kind == "embedded_s2")
    portal_tokens_est = max(1, (s2_count * 900) + (jev_s1_count * 150) + (blood_s0_count * 50))
    baseline_source = (
        int(source_tokens_est)
        if isinstance(source_tokens_est, int) and source_tokens_est > 0
        else max(portal_tokens_est * 4, len(nodes) * 25_000)
    )
    speedup_ratio = round(baseline_source / portal_tokens_est, 2)
    return {
        "source_tokens_est": baseline_source,
        "portal_tokens_est": portal_tokens_est,
        "estimated_speedup_ratio": speedup_ratio,
        "blood_s0_steps": blood_s0_count,
        "decision_point_steps": jev_s1_count + s2_count,
    }


def build_default_s2_llm_fn(
    *,
    client: Any | None = None,
    key_resolver: Callable[[], str | None] | None = None,
) -> Callable[[str, list[dict[str, Any]]], Any] | None:
    """Build a live OpenRouter ``:floor`` S2 synthesizer callback if a key is available.

    Uses zero ``max_tokens`` caps, zero USD/RPM spend caps (``daily_budget_usd=None``),
    and ``auto_provider_routing=True`` (``sort="price"``). Returns ``None`` when no key
    is configured so offline callers gracefully fall back to deterministic planning.
    """
    try:
        from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
        from fractalpus.intel.openrouter_client import (
            OpenRouterClient,
            resolve_openrouter_key,
        )
    except Exception:
        return None

    model = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    if client is None:
        resolver = key_resolver or resolve_openrouter_key
        if not resolver():
            return None
        active_client = OpenRouterClient(
            default_model=model,
            daily_budget_usd=None,
            auto_provider_routing=True,
            fail_open=True,
        )
    else:
        active_client = client

    system_prompt = (
        "You are Fractalpus Auto-Composer (System-2 Portal Synthesizer). "
        "Return strict JSON matching PortalCompositionV1 with keys: "
        "composition_id (optional), goal, nodes (list of objects with id, kind, target_id, "
        "input_bindings, depends_on, output_key, needs_synthesis, spec). "
        "Allowed node kinds: call, det, embedded_s2, jev_s1, branch. "
        "Use 'call' for smartscript targets, 'det' for cli/blood targets, "
        "'embedded_s2' with target_id='portal:embedded_s2', and 'jev_s1' with "
        "target_id='portal:jev_s1' (spec.wire_type='choice'). "
        "Every target_id for 'call'/'det' MUST come from the provided catalog unless "
        "needs_synthesis=true. Every $node_id.output_key reference MUST point to an "
        "ancestor in depends_on and match its output_key. Never include cron/timer/sleep keys "
        "or secrets."
    )

    def _synthesize(goal: str, catalog_items: list[dict[str, Any]]) -> dict[str, Any]:
        compact_catalog = [
            {
                "id": item.get("id"),
                "kind": item.get("kind"),
                "command": item.get("command", ""),
                "description": item.get("description", ""),
                "tags": item.get("tags", []),
            }
            for item in catalog_items
        ]
        user_prompt = json.dumps(
            {"goal": goal, "catalog": compact_catalog},
            ensure_ascii=False,
        )
        res = active_client.ask_json(
            user_prompt,
            system=system_prompt,
            model=model,
            temperature=0.1,
            max_tokens=None,
        )
        if not getattr(res, "ok", False):
            raise RuntimeError(str(getattr(res, "error", None) or "openrouter_call_failed"))
        parsed = getattr(res, "parsed_json", None)
        if isinstance(parsed, Mapping):
            return dict(parsed)
        text = getattr(res, "text", "")
        if isinstance(text, str) and text.strip():
            loaded = json.loads(text)
            if isinstance(loaded, Mapping):
                return dict(loaded)
        raise RuntimeError("openrouter_empty_json_response")

    return _synthesize


def _extract_jev_bool(answer_map: Mapping[str, Any], key: str) -> bool | None:
    entry = answer_map.get(key)
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, (int, float)):
        return float(entry) >= 0.5
    if isinstance(entry, Mapping):
        for field_name in ("value", "answer", "result"):
            val = entry.get(field_name)
            if isinstance(val, bool):
                return val
            if isinstance(val, str) and val.strip().lower() in {"yes", "true", "pass"}:
                return True
            if isinstance(val, str) and val.strip().lower() in {"no", "false", "fail"}:
                return False
        for prob_key in ("noul", "probability", "p", "score", "yes_probability", "confidence"):
            val = entry.get(prob_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val) >= 0.5
    return None


def _extract_jev_choice(answer_map: Mapping[str, Any], key: str) -> str:
    entry = answer_map.get(key)
    if isinstance(entry, str) and entry.strip():
        return entry.strip().lower()
    if isinstance(entry, Mapping):
        for field_name in ("choice", "value", "selected", "answer", "label"):
            val = entry.get(field_name)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            best_k = max(
                probs.items(),
                key=lambda kv: float(kv[1]) if isinstance(kv[1], (int, float)) else -1.0,
            )[0]
            return str(best_k).strip().lower()
    return "cannot-tell"


def build_default_jev_fn(
    *,
    ask_pack_fn: Callable[..., Any] | None = None,
    key_resolver: Callable[[], str | None] | None = None,
) -> Callable[[dict[str, Any], str], Any] | None:
    """Build a live hosted ``jev-1.16.0`` appraisal callback if a Jev API key is available.

    Imports ``HOSTED_JEV_MODEL_ID`` from :mod:`fractalpus.budget.ledger` and runs with
    zero USD spend caps (``enforce_budget=False``, ``budget_run_cap_usd=None``,
    ``budget_daily_cap_usd=None``). Returns ``None`` when no key is configured.
    """
    try:
        from fractalpus import jev_adapter
        from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
    except Exception:
        return None

    if ask_pack_fn is None:
        resolver = key_resolver or getattr(jev_adapter, "resolve_api_key", None)
        if not callable(resolver) or not resolver():
            return None
        active_ask_pack = jev_adapter.ask_pack
    else:
        active_ask_pack = ask_pack_fn

    def _appraise(plan_dict: dict[str, Any], goal: str) -> dict[str, Any]:
        nodes = plan_dict.get("nodes", [])
        compact_nodes = [
            {
                "id": n.get("id"),
                "kind": n.get("kind"),
                "target_id": n.get("target_id"),
                "needs_synthesis": bool(n.get("needs_synthesis", False)),
                "depends_on": n.get("depends_on", []),
            }
            for n in (nodes if isinstance(nodes, Sequence) else ())
            if isinstance(n, Mapping)
        ]
        state = {
            "goal": goal,
            "composition_id": plan_dict.get("composition_id"),
            "nodes": compact_nodes,
        }
        questions = [
            {
                "id": "covers_goal",
                "type": "noul",
                "instructions": (
                    "Does this portal composition DAG reasonably cover the stated goal "
                    "using real healthy catalog capabilities without major missing steps?"
                ),
            },
            {
                "id": "missing_safety_gate",
                "type": "noul",
                "instructions": (
                    "Is this portal composition missing a required safety or verification gate "
                    "(such as a jev_s1 or branch node) before downstream execution?"
                ),
            },
            {
                "id": "verdict",
                "type": "choice",
                "criteria": {
                    "proceed": "Plan covers the goal using healthy catalog capabilities with a safety/verification gate.",
                    "revise": "Plan is close but needs adjustment, better target selection, or an added gate.",
                    "hold": "Plan is missing core capabilities, contains unbuilt stubs, or is unsafe to graduate.",
                },
                "instructions": (
                    "Choose whether to proceed with graduating this portal, revise it, or hold it."
                ),
            },
        ]
        decision = active_ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.smartscripts.auto_composer.appraisal",
            enforce_budget=False,
            budget_run_cap_usd=None,
            budget_daily_cap_usd=None,
        )
        status = str(getattr(decision, "status", "") or "").strip().lower()
        if status != "ok":
            err = (
                getattr(decision, "http_error_summary", None)
                or getattr(decision, "error_code", None)
                or getattr(decision, "fallback_reason", None)
                or f"jev_status_{status or 'unknown'}"
            )
            return {
                "source": "jev_unavailable",
                "verdict": "cannot-tell",
                "covers_goal": None,
                "error": str(err),
                "model": getattr(decision, "answered_model", None) or HOSTED_JEV_MODEL_ID,
            }

        raw_answer = getattr(decision, "answer", None)
        if isinstance(raw_answer, Mapping):
            nested_answers = raw_answer.get("answers")
            answer_map = nested_answers if isinstance(nested_answers, Mapping) else raw_answer
        else:
            answer_map = {}
        covers_goal = _extract_jev_bool(answer_map, "covers_goal")
        missing_gate = _extract_jev_bool(answer_map, "missing_safety_gate")
        verdict = _extract_jev_choice(answer_map, "verdict")
        reused = [
            n["target_id"]
            for n in compact_nodes
            if n.get("kind") in {"call", "det"} and not n.get("needs_synthesis")
        ]
        return {
            "source": "jev_s1",
            "model": getattr(decision, "answered_model", None) or HOSTED_JEV_MODEL_ID,
            "call_id": getattr(decision, "call_id", None),
            "latency_ms": getattr(decision, "latency_ms", None),
            "covers_goal": covers_goal,
            "missing_safety_gate": bool(missing_gate) if missing_gate is not None else False,
            "unnecessary_complexity": len(compact_nodes) > 12,
            "portal_reuse_score": round(len(reused) / max(1, len(compact_nodes)), 3),
            "verdict": verdict,
        }

    return _appraise


def compose_portal_plan(
    goal: str,
    catalog: Sequence[PortalNode],
    *,
    llm_fn: Callable[[str, list[dict[str, Any]]], Any] | None = None,
    jev_fn: Callable[[dict[str, Any], str], Any] | None = None,
    auto_wire: bool = False,
    visited_stack: Sequence[str] | None = None,
    composition_id: str | None = None,
    top_k: int = 12,
    source_tokens_est: int | None = None,
) -> PortalCompositionV1:
    """Synthesize, appraise, and fail-closed validate a ``PortalCompositionV1`` DAG."""
    if not isinstance(goal, str) or not goal.strip():
        raise PortalValidationError("goal must be a non-empty string")

    comp_id = composition_id or f"portal-{_slugify(goal)}"
    top_catalog = search_portal_catalog(catalog, goal, top_k=top_k, healthy_only=True)
    # Also ensure best clause-matched nodes are visible to both S2 and deterministic fallback.
    seen_top_ids = {n.id for n in top_catalog}
    for clause in _split_goal_clauses(goal):
        best = _match_best_node_for_clause(clause, catalog)
        if best is not None and best.id not in seen_top_ids:
            top_catalog.append(best)
            seen_top_ids.add(best.id)
    top_catalog_dicts = [n.to_dict() for n in top_catalog]

    effective_llm_fn = llm_fn
    if effective_llm_fn is None and auto_wire:
        effective_llm_fn = build_default_s2_llm_fn()

    effective_jev_fn = jev_fn
    if effective_jev_fn is None and auto_wire:
        effective_jev_fn = build_default_jev_fn()

    candidate: PortalCompositionV1 | None = None
    synth_source = "deterministic_fallback"

    # Gear 2A (S2, fail-open)
    if effective_llm_fn is not None:
        try:
            raw = effective_llm_fn(goal, top_catalog_dicts)
            if isinstance(raw, str):
                raw = json.loads(raw)
            if isinstance(raw, Mapping):
                merged = dict(raw)
                merged.setdefault("composition_id", comp_id)
                merged.setdefault("goal", goal)
                candidate = PortalCompositionV1.from_dict(merged)
                synth_source = "llm_s2"
        except Exception:
            candidate = None

    if candidate is None:
        candidate = _deterministic_portal_fallback(goal, top_catalog, comp_id)
        synth_source = "deterministic_fallback"

    # Gear 1 (Jev S1, fail-open with honest jev_unavailable tracking)
    appraisal: dict[str, Any] | None = None
    if effective_jev_fn is not None:
        try:
            raw_appraisal = effective_jev_fn(candidate.to_dict(), goal)
            if isinstance(raw_appraisal, Mapping):
                appraisal = dict(raw_appraisal)
                appraisal.setdefault("source", "jev_s1")
            else:
                appraisal = {
                    "source": "jev_unavailable",
                    "verdict": "cannot-tell",
                    "covers_goal": None,
                    "error": f"TypeError:expected_mapping_got_{type(raw_appraisal).__name__}",
                }
        except Exception as exc:
            appraisal = {
                "source": "jev_unavailable",
                "verdict": "cannot-tell",
                "covers_goal": None,
                "error": type(exc).__name__,
            }

    if appraisal is None:
        appraisal = _default_jev_appraisal(candidate, catalog=catalog)

    # Gear 0 (S0, fail-closed)
    report = validate_portal_plan(
        candidate,
        catalog=catalog,
        visited_stack=visited_stack,
        raise_on_error=True,
    )

    catalog_by_id = {n.id: n for n in catalog}
    reused_smartscripts = sorted(
        {
            n.target_id
            for n in candidate.nodes
            if n.target_id in catalog_by_id and catalog_by_id[n.target_id].kind == "smartscript"
        }
    )
    reused_tools = sorted(
        {
            n.target_id
            for n in candidate.nodes
            if n.target_id in catalog_by_id and catalog_by_id[n.target_id].kind in {"cli", "blood"}
        }
    )
    lineage = {
        "parent_smartscripts": reused_smartscripts,
        "reused_tools": reused_tools,
        "composition_depth": report.composition_depth,
        "visited_stack": list(visited_stack or ()),
    }
    metadata = dict(candidate.metadata)
    metadata["synthesizer"] = synth_source
    decision_points = _extract_decision_points(candidate.nodes)
    compression_estimate = _estimate_compression(
        candidate.nodes, source_tokens_est=source_tokens_est
    )

    return PortalCompositionV1(
        composition_id=candidate.composition_id,
        goal=candidate.goal,
        nodes=candidate.nodes,
        schema_version=PORTAL_SCHEMA_VERSION,
        topo_order=report.topo_order,
        composition_depth=report.composition_depth,
        lineage=lineage,
        jev_appraisal=appraisal,
        decision_points=decision_points,
        compression_estimate=compression_estimate,
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# 4. Portal Execution Compilation & Atomic Graduation
# ---------------------------------------------------------------------------


def render_smartscript_v2_dag(
    plan: PortalCompositionV1 | Mapping[str, Any],
    catalog: Sequence[PortalNode] | None = None,
) -> dict[str, Any]:
    """Compile a validated ``PortalCompositionV1`` into a ``smartscript.v2`` Hybrid DAG dict."""
    comp = plan if isinstance(plan, PortalCompositionV1) else PortalCompositionV1.from_dict(plan)
    validate_portal_plan(comp, catalog=catalog, raise_on_error=True)

    catalog_by_id = {n.id: n for n in (catalog or ())}
    dag_nodes: list[dict[str, Any]] = []

    for node in comp.nodes:
        spec = copy.deepcopy(node.spec)
        spec["output_key"] = node.output_key
        if node.input_bindings:
            spec["input_bindings"] = copy.deepcopy(node.input_bindings)
        if node.fallback_node:
            spec["fallback_node"] = node.fallback_node
        if node.needs_synthesis:
            spec["needs_synthesis"] = True
        if node.target_id and get_portal_verb_spec(node.target_id) is not None:
            spec["portal_verb"] = node.target_id

        if node.kind == "call":
            cat = catalog_by_id.get(node.target_id)
            digest = cat.content_hash if cat is not None else canonical_hash(node.target_id)
            safe_target = re.sub(r"[^A-Za-z0-9._:/-]+", "-", node.target_id or node.id)
            spec["ref"] = f"{safe_target}@sha256:{digest}"
            spec["target_id"] = node.target_id
            dag_kind = "call"
        elif node.kind == "det":
            cat = catalog_by_id.get(node.target_id)
            if not any(spec.get(k) for k in ("callable", "command", "ref")):
                spec["command"] = (
                    cat.command if (cat is not None and cat.command) else f"fractalpus {node.target_id}"
                )
            spec["target_id"] = node.target_id
            dag_kind = "det"
        elif node.kind == "embedded_s2":
            dag_kind = "embedded_s2" if "embedded_s2" in ALL_NODE_KINDS else "escalate_s2"
            spec["portal_kind"] = "embedded_s2"
            spec.setdefault("structured_output", "json")
            if not (
                (isinstance(spec.get("prompt_template"), str) and spec["prompt_template"].strip())
                or (isinstance(spec.get("prompt"), str) and spec["prompt"].strip())
            ):
                spec["prompt_template"] = f"Synthesize structured JSON for portal goal: {comp.goal}"
            spec["target_id"] = node.target_id or "portal:embedded_s2"
        elif node.kind == "jev_s1":
            dag_kind = "jev_s1"
            wire_type = str(spec.get("wire_type", "choice"))
            if wire_type not in ALLOWED_JEV_WIRE_TYPES:
                wire_type = "choice"
            spec["wire_type"] = wire_type
            spec["target_id"] = node.target_id or "portal:jev_s1"
        elif node.kind == "branch":
            dag_kind = "branch"
            spec.setdefault("routes", {})
            spec["target_id"] = node.target_id or "portal:branch"
        else:  # pragma: no cover - guarded by validate_portal_plan
            raise PortalValidationError(f"Unsupported node kind {node.kind!r}")

        dag_nodes.append(
            {
                "id": node.id,
                "kind": dag_kind,
                "depends_on": list(node.depends_on),
                "spec": spec,
            }
        )

    dag_plan = compile_dag(
        plan_id=comp.composition_id,
        nodes=dag_nodes,
        metadata={
            "portal_schema_version": comp.schema_version,
            "portal_hash": comp.canonical_hash(),
            "goal": comp.goal,
            "composition_depth": comp.composition_depth,
            "lineage": copy.deepcopy(comp.lineage),
            "jev_appraisal": copy.deepcopy(comp.jev_appraisal),
            "decision_points": copy.deepcopy(list(comp.decision_points)),
            "compression_estimate": copy.deepcopy(comp.compression_estimate),
        },
    )
    return dag_plan.to_dict()


_HOLD_VERDICTS: frozenset[str] = frozenset({"fail", "fails", "reject", "revise", "hold"})
_ESCALATE_VERDICTS: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain", "escalate"}
)
_ACT_VERDICTS: frozenset[str] = frozenset({"pass", "proceed", "act", "approve", "satisfies"})


def _evaluate_graduation_gate(
    comp: PortalCompositionV1,
    *,
    allow_unverified_offline: bool = False,
) -> tuple[str, str]:
    """Law-4 three-outcome graduation gate: returns ('act' | 'escalate' | 'hold', reason)."""
    appraisal = comp.jev_appraisal if isinstance(comp.jev_appraisal, Mapping) else {}
    verdict = str(appraisal.get("verdict", "") or "").strip().lower()
    source = str(appraisal.get("source", "") or "").strip().lower()
    covers_goal = appraisal.get("covers_goal")
    missing_safety_gate = appraisal.get("missing_safety_gate")
    has_synthesis_gap = any(n.needs_synthesis for n in comp.nodes)

    # 1. HOLD: explicit failure, unmet goal, missing safety gate, or unbuilt synthesis nodes
    if covers_goal is False:
        return "hold", "jev_appraisal_covers_goal_false"
    if verdict in _HOLD_VERDICTS:
        return "hold", f"jev_verdict_{verdict}"
    if missing_safety_gate is True:
        return "hold", "missing_safety_gate"
    if has_synthesis_gap:
        return "hold", "contains_needs_synthesis_nodes"

    # 2. ESCALATE: uncertain / unavailable Jev, or unverified offline fallback without opt-in
    if verdict in _ESCALATE_VERDICTS:
        return "escalate", f"jev_verdict_{verdict}"
    if source == "jev_unavailable":
        return "escalate", f"jev_unavailable:{appraisal.get('error', 'unknown')}"
    if not appraisal or (source == "deterministic_fallback" and not allow_unverified_offline):
        return "escalate", "unverified_offline_fallback_requires_jev_or_opt_in"

    # 3. ACT: affirmative Jev approval or explicit allow_unverified_offline on covered plan
    if source == "deterministic_fallback" and allow_unverified_offline:
        return "act", "allow_unverified_offline_clause_covered"
    if covers_goal is True and (not verdict or verdict in _ACT_VERDICTS):
        return "act", f"jev_approved:{verdict or 'covers_goal'}"

    return "escalate", f"ambiguous_appraisal:verdict={verdict!r},covers_goal={covers_goal!r}"


def graduate_portal(
    plan: PortalCompositionV1 | Mapping[str, Any],
    store_dir: str | Path,
    *,
    catalog: Sequence[PortalNode] | None = None,
    allow_unverified_offline: bool = False,
    raise_on_hold: bool = False,
) -> dict[str, Any]:
    """Atomically graduate a verified portal composition into ``<store_dir>/<id>.portal.json``.

    Enforces Law-4 three-outcome consequential intelligence gating:
    - ``hold``: writes ZERO files; returns ``status="held", outcome="hold", graduated=False``.
    - ``escalate``: writes ZERO files; returns ``status="escalated", outcome="escalate", graduated=False``.
    - ``act``: atomically writes ``.portal.json``; returns ``status="graduated", outcome="act", graduated=True``.
    """
    comp = plan if isinstance(plan, PortalCompositionV1) else PortalCompositionV1.from_dict(plan)
    report = validate_portal_plan(comp, catalog=catalog, raise_on_error=True)

    outcome, reason = _evaluate_graduation_gate(
        comp, allow_unverified_offline=allow_unverified_offline
    )
    if outcome == "hold":
        if raise_on_hold:
            raise PortalValidationError(f"Graduation held ({reason})")
        return {
            "status": "held",
            "outcome": "hold",
            "graduated": False,
            "composition_id": comp.composition_id,
            "reason": reason,
            "jev_appraisal": copy.deepcopy(comp.jev_appraisal),
        }
    if outcome == "escalate":
        return {
            "status": "escalated",
            "outcome": "escalate",
            "graduated": False,
            "composition_id": comp.composition_id,
            "reason": reason,
            "jev_appraisal": copy.deepcopy(comp.jev_appraisal),
        }

    dag_dict = render_smartscript_v2_dag(comp, catalog=catalog)

    target_dir = Path(store_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    safe_id = comp.composition_id
    target_path = target_dir / f"{safe_id}.portal.json"

    # Never clobber non-portal / immutable Bucket-A files
    if target_path.name in {"capability_index.json", "manifest.json"} or not target_path.name.endswith(
        ".portal.json"
    ):
        raise PortalValidationError(f"Refusing to write non-portal path: {target_path}")

    body = {
        "schema_version": PORTAL_SCHEMA_VERSION,
        "dag_schema_version": PLAN_SCHEMA_VERSION,
        "composition": comp.to_dict(),
        "smartscript_v2_dag": dag_dict,
        "lineage": {
            **copy.deepcopy(comp.lineage),
            "visited_targets": list(report.visited_targets),
            "composition_depth": report.composition_depth,
        },
    }
    content_sha256 = hashlib.sha256(canonical_json_dumps(body).encode("utf-8")).hexdigest()
    body["content_sha256"] = content_sha256

    serialized = json.dumps(body, indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{safe_id}.",
        suffix=".portal.tmp",
        dir=str(target_dir),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return {
        "status": "graduated",
        "outcome": "act",
        "graduated": True,
        "composition_id": comp.composition_id,
        "path": str(target_path),
        "content_sha256": content_sha256,
        "dag_hash": canonical_hash(dag_dict),
        "lineage": body["lineage"],
    }


__all__ = [
    "PORTAL_CATALOG_KINDS",
    "PORTAL_NODE_KINDS",
    "PORTAL_SCHEMA_VERSION",
    "PortalCompositionNode",
    "PortalCompositionV1",
    "PortalNode",
    "PortalValidationError",
    "PortalValidationReport",
    "PortalVerbSpec",
    "build_default_jev_fn",
    "build_default_s2_llm_fn",
    "compose_portal_plan",
    "discover_portal_catalog",
    "get_portal_verb_handler",
    "get_portal_verb_spec",
    "graduate_portal",
    "list_registered_portal_verbs",
    "register_portal_verb",
    "render_smartscript_v2_dag",
    "search_portal_catalog",
    "validate_portal_plan",
]
