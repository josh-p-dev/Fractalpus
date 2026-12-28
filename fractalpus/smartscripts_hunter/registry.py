"""Discoverable composable SmartScript component registry with nested DAG validation."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from fractalpus.smartscripts_hunter.airgap import (
    _atomic_write_lock,
    ensure_git_info_exclude,
    redact_user_home,
    safe_write_json,
    scrub_structure,
)

REGISTRY_SCHEMA_VERSION = "composable_registry.v1"
DEFAULT_REGISTRY_RELPATH = Path(".ops") / "smartscripts" / "composable_registry.json"

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BANNED_CAP_KEYS = frozenset({"max_tokens", "max_completion_tokens", "max_usd", "usd_cap", "cost_cap_usd"})


class RegistryValidationError(ValueError):
    """Raised when a composable tool violates schema, safety, or acyclicity rules."""


def canonical_digest(payload: Any) -> str:
    """Deterministic SHA-256 hex digest of a JSON-serializable object."""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _tokenize(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= 2}


def validate_no_invented_caps(dag: dict[str, Any]) -> None:
    """Fail-closed check ensuring OpenRouter ``:floor`` nodes carry zero artificial caps."""
    for node in dag.get("nodes", []):
        if not isinstance(node, dict):
            continue
        kind = str(node.get("kind", ""))
        if kind in {"embedded_s2", "llm_s2"}:
            for key in _BANNED_CAP_KEYS:
                if key in node and node[key] is not None:
                    raise RegistryValidationError(
                        f"Node {node.get('id')!r} sets banned cap {key!r}; "
                        "OpenRouter :floor routing must remain uncapped."
                    )
            effort = node.get("effort")
            if isinstance(effort, str) and effort.strip().lower() == "none":
                raise RegistryValidationError(
                    f"Node {node.get('id')!r} sets banned effort='none'."
                )
            model = str(node.get("model", ""))
            provider = node.get("provider")
            if ":floor" in model:
                if not isinstance(provider, dict) or provider.get("sort") != "price":
                    raise RegistryValidationError(
                        f"Node {node.get('id')!r} uses ':floor' model without provider.sort='price'."
                    )


@dataclass
class ComposableTool:
    """Typed, discoverable, composable ``smartscript.v2`` component."""

    tool_id: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    dag: dict[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = field(default_factory=tuple)
    composes: tuple[str, ...] = field(default_factory=tuple)
    source: str = "composition_reflex"
    status: str = "active"
    content_hash: str = ""
    invocation_template: str = ""
    lineage: tuple[str, ...] = field(default_factory=tuple)
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _SAFE_ID_RE.match(self.tool_id):
            raise RegistryValidationError(f"Invalid tool_id: {self.tool_id!r}")
        if not self.content_hash:
            self.content_hash = canonical_digest(
                {
                    "tool_id": self.tool_id,
                    "input_schema": self.input_schema,
                    "output_schema": self.output_schema,
                    "dag": self.dag,
                    "composes": list(self.composes),
                }
            )
        if not self.invocation_template:
            params = " ".join(f"--{k} <{k}>" for k in sorted(self.input_schema.get("properties", {})))
            self.invocation_template = f"fractalpus smartscripts run {self.tool_id} {params}".strip()

    @property
    def immutable_ref(self) -> str:
        return f"{self.tool_id}@{self.content_hash}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "dag": self.dag,
            "tags": list(self.tags),
            "composes": list(self.composes),
            "source": self.source,
            "status": self.status,
            "content_hash": self.content_hash,
            "immutable_ref": self.immutable_ref,
            "invocation_template": self.invocation_template,
            "lineage": list(self.lineage),
            "metrics": self.metrics,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ComposableTool:
        return cls(
            tool_id=str(raw["tool_id"]),
            description=str(raw.get("description", "")),
            input_schema=dict(raw.get("input_schema") or {}),
            output_schema=dict(raw.get("output_schema") or {}),
            dag=dict(raw.get("dag") or {}),
            tags=tuple(raw.get("tags") or ()),
            composes=tuple(raw.get("composes") or ()),
            source=str(raw.get("source", "composition_reflex")),
            status=str(raw.get("status", "active")),
            content_hash=str(raw.get("content_hash", "")),
            invocation_template=str(raw.get("invocation_template", "")),
            lineage=tuple(raw.get("lineage") or ()),
            metrics=dict(raw.get("metrics") or {}),
        )


def _strip_ref_hash(ref: str) -> str:
    return ref.split("@", 1)[0]


class ComposableRegistry:
    """Repo-scoped persistent registry of composable SmartScript components."""

    def __init__(self, repo_root: Path, *, registry_path: Path | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.path = (registry_path or (self.repo_root / DEFAULT_REGISTRY_RELPATH)).resolve()
        self._tools: dict[str, ComposableTool] = {}
        self.load()

    def load(self) -> None:
        self._tools.clear()
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for entry in raw.get("tools", {}).values() if isinstance(raw.get("tools"), dict) else []:
            try:
                tool = ComposableTool.from_dict(entry)
                self._tools[tool.tool_id] = tool
            except (KeyError, RegistryValidationError):
                continue

    def save(self) -> Path:
        ensure_git_info_exclude(self.repo_root)
        payload = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "tools": {tid: t.to_dict() for tid, t in sorted(self._tools.items())},
        }
        written, _ = safe_write_json(self.path, payload, repo_root=self.repo_root)
        return written

    def validate_no_cycles(self, tool_id: str, composes: tuple[str, ...]) -> None:
        """Fail-closed recursive composition cycle detection via ``visited_stack``."""
        visited: set[str] = {tool_id}

        def _walk(target_ref: str) -> None:
            target_id = _strip_ref_hash(target_ref)
            if target_id in visited:
                raise RegistryValidationError(
                    f"Recursive composition cycle detected involving {target_id!r}"
                )
            target = self._tools.get(target_id)
            if target is None:
                return
            visited.add(target_id)
            for child in target.composes:
                _walk(child)
            visited.remove(target_id)

        for ref in composes:
            _walk(ref)

    def register(self, tool: ComposableTool, *, allow_overwrite: bool = True) -> ComposableTool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _atomic_write_lock(self.path):
            self.load()
            if tool.tool_id in self._tools and not allow_overwrite:
                raise RegistryValidationError(f"Tool already registered: {tool.tool_id!r}")
            validate_no_invented_caps(tool.dag)
            self.validate_no_cycles(tool.tool_id, tool.composes)
            self._tools[tool.tool_id] = tool
            ensure_git_info_exclude(self.repo_root)
            payload = {
                "schema_version": REGISTRY_SCHEMA_VERSION,
                "tools": {tid: t.to_dict() for tid, t in sorted(self._tools.items())},
            }
            safe_write_json(self.path, payload, repo_root=self.repo_root, acquire_lock=False)
        return tool

    def get(self, tool_id: str) -> ComposableTool | None:
        return self._tools.get(_strip_ref_hash(tool_id))

    def list_tools(self) -> list[ComposableTool]:
        return [self._tools[k] for k in sorted(self._tools)]

    def compose_ref(self, tool_id: str) -> str:
        tool = self.get(tool_id)
        if tool is None:
            raise RegistryValidationError(f"Unknown composable tool: {tool_id!r}")
        return tool.immutable_ref

    def find_matching(
        self,
        intent_text: str,
        *,
        min_score: float = 0.35,
    ) -> tuple[ComposableTool, float] | None:
        """Return the highest-scoring active tool matching ``intent_text``."""
        query_tokens = _tokenize(intent_text)
        if not query_tokens:
            return None
        best_tool: ComposableTool | None = None
        best_score = 0.0
        for tool in self._tools.values():
            if tool.status != "active":
                continue
            corpus = " ".join([tool.tool_id.replace("-", " ").replace("_", " "), tool.description, *tool.tags])
            tool_tokens = _tokenize(corpus)
            if not tool_tokens:
                continue
            overlap = len(query_tokens & tool_tokens)
            if overlap == 0:
                continue
            score = overlap / len(query_tokens)
            if score > best_score:
                best_score = score
                best_tool = tool
        if best_tool is not None and best_score >= min_score:
            return best_tool, round(best_score, 4)
        return None

    def export_upstream(self, tool_id: str, out_dir: Path) -> Path:
        """Export a tool package scrubbed of secrets and machine-local paths."""
        tool = self.get(tool_id)
        if tool is None:
            raise RegistryValidationError(f"Cannot export unknown tool: {tool_id!r}")
        raw = tool.to_dict()
        cleaned, _ = scrub_structure(raw)
        portable = json.loads(redact_user_home(json.dumps(cleaned)))
        portable["exported_for_upstream"] = True
        target = out_dir.resolve() / f"{tool.tool_id}.composable.json"
        written, _ = safe_write_json(target, portable)
        return written
