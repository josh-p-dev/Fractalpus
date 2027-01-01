"""3-Tier Hybrid Autonomic SmartScript Auto-Composer.

Pure Python 3.10+ stdlib (reusing existing Fractalpus modules cleanly).

Combines three honest, composable tiers to turn a natural-language goal into a
typed, cycle-free ``smartscript.v2`` DAG composition plan:

- **S0 (``<10ms``, ``$0`` deterministic):**
  Open token/synonym scoring over semantic port types AND live catalog pack
  descriptions/tags/names to infer ``goal_outputs`` and ``available_inputs``,
  solved deterministically via :func:`fractalpus.smartscripts.port_graph.find_composition_paths`.
- **S1 (Hosted ``jev-1.16.0`` when keyed):**
  Reuses :mod:`fractalpus.smartscripts.jev_s1_adapter` (``ask_s1_pack``,
  ``decide_tri_state``, ``ConformalGate``, ``HOSTED_JEV_MODEL_ID``) to score
  and verify candidate plans ONLY when ``use_jev=True`` and a Jev/Typesafe
  API key env var (``TYPESAFE_API_KEY`` / ``JEV_API_KEY``) is actually set.
- **S2 (OpenRouter ``:floor`` ``deepseek/deepseek-v4.1-flash-1214:floor`` when keyed):**
  Reuses :mod:`fractalpus.intel.openrouter_client` (zero ``max_tokens`` caps,
  ``sort=price``, existing cache) ONLY when ``use_s2=True``,
  ``OPENROUTER_API_KEY`` is set, and S0 has unsatisfied outputs or the goal
  explicitly requests novel workflow planning.

Consent-gated crystallization validates ``smartscript.v2`` structure and
acyclicity via :class:`graphlib.TopologicalSorter`, refuses accidental
overwrites unless ``overwrite=True``, and writes atomically under
``<store_dir>/compositions/<save_as>.smartscript.json``.
"""

from __future__ import annotations

import graphlib
import hashlib
import hmac
import importlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
)
from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    JevQuestionPack,
    ask_s1_pack,
    build_debiased_choice_questions,
    decide_tri_state,
    plan_shared_state_packing,
    validate_wire_questions,
)
from fractalpus.smartscripts.port_graph import (
    KNOWN_PORT_TYPES,
    PLAN_SCHEMA_VERSION,
    CompositionPlan,
    PackPortNode,
    find_composition_paths,
    load_port_catalog,
)
from fractalpus.smartscripts.s2_providers import (
    MultimodalMediaAttachment,
    MultimodalS2Request,
    S2PolicyViolationError,
    S2ProviderRegistry,
    enforce_pre_dispatch_guards,
    is_model_banned_safe,
)

__all__ = [
    "AUTO_COMPOSER_SCHEMA_VERSION",
    "HOSTED_JEV_MODEL_ID",
    "OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL",
    "_validate_save_slug",
    "build_plan_depot_expr",
    "compose_goal",
    "compose_motifs_to_smartscript_v2",
    "compose_multimodal_s0_s1_s2_dag",
    "crystallize_composition",
    "execute_plan_via_ssdepot",
    "infer_goal_ports",
    "load_crystallized_composition",
    "seal_smartscript_manifest",
    "synthesize_jev_question_pack",
    "validate_manifest_via_ssdepot",
    "verify_smartscript_manifest_seal",
]

AUTO_COMPOSER_SCHEMA_VERSION = PLAN_SCHEMA_VERSION

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "for",
        "from",
        "get",
        "give",
        "how",
        "i",
        "in",
        "into",
        "is",
        "it",
        "make",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "please",
        "run",
        "show",
        "that",
        "the",
        "this",
        "to",
        "up",
        "use",
        "using",
        "want",
        "with",
        "would",
    }
)

_CANONICAL_PORT_MAP: dict[str, str] = {p.lower(): p for p in KNOWN_PORT_TYPES}

# Open semantic synonym lexicon mapping canonical port types -> concept tokens.
# Scored jointly with live catalog pack descriptions/tags/names (never closed).
_PORT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "GitState": (
        "git",
        "commit",
        "commits",
        "history",
        "branch",
        "branches",
        "status",
        "repo",
        "repository",
        "log",
        "head",
        "morning",
        "sync",
    ),
    "GitDiff": (
        "diff",
        "diffs",
        "patch",
        "changes",
        "changed",
        "compare",
        "comparison",
        "commit",
        "commits",
        "delta",
    ),
    "DiffReview": (
        "review",
        "code-review",
        "codereview",
        "pr-review",
        "critique",
        "diff",
        "feedback",
    ),
    "PrSummary": (
        "pr",
        "pull-request",
        "pull",
        "request",
        "pr-summary",
        "merge-request",
        "explainer",
    ),
    "MarkdownBrief": (
        "brief",
        "briefing",
        "summary",
        "summarize",
        "digest",
        "report",
        "overview",
        "recap",
        "markdown",
        "notes",
        "onboarding",
        "morning",
    ),
    "ArchitectureTour": (
        "architecture",
        "tour",
        "walkthrough",
        "onboarding",
        "onboard",
        "codebase",
        "structure",
        "map",
        "overview",
        "guide",
        "repo-map",
    ),
    "RepoGraph": (
        "graph",
        "dependency",
        "dependencies",
        "deps",
        "topology",
        "symbol",
        "symbols",
        "repograph",
        "codebase",
        "map",
        "module",
        "modules",
    ),
    "HtmlArtifact": (
        "html",
        "webpage",
        "page",
        "web",
        "visual",
        "visualize",
        "visualization",
        "dashboard",
        "render",
        "interactive",
        "site",
        "report-page",
    ),
    "VisualDiff": (
        "visual",
        "visual-diff",
        "screenshot",
        "screenshots",
        "capture",
        "ui-diff",
        "image",
        "pixel",
        "render",
    ),
    "SecurityReport": (
        "security",
        "audit",
        "secret",
        "secrets",
        "vuln",
        "vulns",
        "vulnerability",
        "vulnerabilities",
        "cve",
        "compliance",
        "hardening",
        "threat",
        "scan",
        "scanner",
    ),
    "AuditReport": (
        "audit",
        "audits",
        "hygiene",
        "compliance",
        "check",
        "inspection",
        "verify",
    ),
    "WorktreeReport": (
        "worktree",
        "worktrees",
        "branch-status",
        "hygiene",
        "stale",
        "cleanup",
        "orphan",
    ),
    "ChangelogDraft": (
        "changelog",
        "release-note",
        "release-notes",
        "notes",
        "draft",
        "announce",
        "announcement",
        "changes",
    ),
    "ReleaseBundle": (
        "release",
        "ship",
        "announce",
        "announcement",
        "publish",
        "bundle",
        "launch",
        "version",
        "tag",
    ),
    "DialogueScript": (
        "dialogue",
        "dialog",
        "script",
        "hosts",
        "two-host",
        "conversation",
        "voice",
        "narrate",
        "narration",
        "podcast",
        "episode",
    ),
    "PodcastEpisode": (
        "podcast",
        "audio",
        "episode",
        "voice",
        "tts",
        "mp3",
        "wav",
        "listen",
        "show",
        "broadcast",
    ),
    "CueSheet": (
        "cue",
        "cues",
        "cuesheet",
        "cue-sheet",
        "timeline",
        "chapter",
        "chapters",
        "podcast",
        "audio",
    ),
    "AudioTrack": (
        "audio",
        "sound",
        "recording",
        "track",
        "voice",
        "mp3",
        "wav",
    ),
    "Transcript": (
        "transcript",
        "transcribe",
        "transcription",
        "captions",
        "subtitles",
        "speech",
        "stt",
    ),
    "RefactorPlan": (
        "refactor",
        "refactoring",
        "dead-code",
        "deadcode",
        "sweep",
        "cleanup",
        "simplify",
        "complexity",
        "debt",
        "prune",
    ),
    "CiTriage": (
        "ci",
        "triage",
        "flaky",
        "flake",
        "pipeline",
        "workflow",
        "failure",
        "failures",
        "failing",
        "build",
        "actions",
        "unblock",
    ),
    "BugRepro": (
        "bug",
        "repro",
        "reproduce",
        "reproduction",
        "crash",
        "exception",
        "bisect",
        "regression",
        "flaky",
        "issue",
    ),
    "DecisionList": (
        "decision",
        "decisions",
        "adr",
        "options",
        "tradeoff",
        "tradeoffs",
        "matrix",
        "choose",
        "choice",
    ),
    "GhostHandsSession": (
        "ghost",
        "browser",
        "desktop",
        "automate",
        "automation",
        "click",
        "ui",
        "ghost_hands",
    ),
}

# Explicit phrasing cues indicating the user wants novel / custom workflow synthesis.
_NOVEL_PLANNING_CUES: tuple[str, ...] = (
    "novel",
    "custom",
    "from scratch",
    "new workflow",
    "new pipeline",
    "invent",
    "design a",
    "synthesize",
    "brand new",
)

# Valid slug for crystallized compositions: letters, digits, underscore, hyphen.
_SAVE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_INPUT_CUE_RE = re.compile(
    r"\b(?:from|using|given|with)\s+(?:a|an|the|my|this)?\s*"
    r"(git\s+diff|git\s+state|repo\s+graph|audio\s+track|audio|transcript|brief|markdown|dialogue\s+script|changelog)\b",
    re.IGNORECASE,
)
_INPUT_CUE_TO_PORT: dict[str, str] = {
    "git diff": "GitDiff",
    "git state": "GitState",
    "repo graph": "RepoGraph",
    "audio track": "AudioTrack",
    "audio": "AudioTrack",
    "transcript": "Transcript",
    "brief": "MarkdownBrief",
    "markdown": "MarkdownBrief",
    "dialogue script": "DialogueScript",
    "changelog": "ChangelogDraft",
}


def _tokenize(text: str) -> list[str]:
    """Return lowercase tokens preserving hyphenated compounds and split pieces."""
    raw = _TOKEN_RE.findall(text.lower())
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw:
        if tok not in _STOPWORDS and tok not in seen:
            seen.add(tok)
            out.append(tok)
        if "-" in tok:
            for part in tok.split("-"):
                if part and part not in _STOPWORDS and part not in seen:
                    seen.add(part)
                    out.append(part)
    return out


def _has_jev_api_key() -> bool:
    """Return True only when an actual Jev/Typesafe API key env var is set."""
    return bool(
        os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("JEV_API_KEY", "").strip()
    )


def _has_openrouter_api_key() -> bool:
    """Return True only when ``OPENROUTER_API_KEY`` env var is set."""
    return bool(os.environ.get("OPENROUTER_API_KEY", "").strip())


def _require_finite_float(
    value: Any,
    field_name: str,
    *,
    default: float = 0.0,
    allow_negative: bool = True,
) -> float:
    """Coerce *value* to a finite float, rejecting bool, non-numeric, NaN, and Inf."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")  # noqa: TRY004
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if not allow_negative and num < 0.0:
        raise ValueError(f"{field_name} must be non-negative, got {value!r}")
    return num


def _requests_novel_planning(goal: str) -> bool:
    lower = goal.lower()
    return any(cue in lower for cue in _NOVEL_PLANNING_CUES)


def _infer_input_ports_from_mapping(
    initial_inputs: Mapping[str, Any] | None,
) -> list[str]:
    if not initial_inputs:
        return []
    inferred: list[str] = []
    for raw_key, raw_val in initial_inputs.items():
        key = str(raw_key).strip()
        if not key:
            continue
        if ":" in key:
            _, hinted_type = key.split(":", 1)
            canon = _CANONICAL_PORT_MAP.get(hinted_type.strip().lower(), hinted_type.strip())
            if canon and canon not in inferred:
                inferred.append(canon)
            continue
        lower_key = key.lower().replace("_", "").replace("-", "")
        matched_port: str | None = None
        for p_lower, p_canon in _CANONICAL_PORT_MAP.items():
            if lower_key == p_lower:
                matched_port = p_canon
                break
        if matched_port is None and isinstance(raw_val, str):
            val_lower = raw_val.strip().lower()
            if val_lower in _CANONICAL_PORT_MAP:
                matched_port = _CANONICAL_PORT_MAP[val_lower]
        if matched_port is None:
            for p_canon, synonyms in _PORT_SYNONYMS.items():
                key_tokens = set(_tokenize(key.replace("_", " ")))
                if key_tokens and any(tok in synonyms for tok in key_tokens):
                    matched_port = p_canon
                    break
        if matched_port and matched_port not in inferred:
            inferred.append(matched_port)
    return inferred


def infer_goal_ports(
    goal: str,
    catalog: Sequence[PackPortNode],
    *,
    repo_root: str | Path = ".",
    initial_inputs: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Infer ``(goal_outputs, available_inputs)`` from a free-text goal (S0, ``<10ms``, ``$0``).

    Uses open token/synonym scoring across semantic port types AND live catalog
    pack descriptions, tags, names, and port metadata so custom/future packs
    are discovered automatically without brittle single-phrase hardcoding.
    """
    if not isinstance(goal, str):
        raise TypeError(f"goal must be a str, got {type(goal).__name__}")
    tokens = _tokenize(goal)
    token_set = set(tokens)
    goal_lower = goal.lower()

    port_scores: dict[str, float] = {}

    def _bump(schema_type: str, amount: float) -> None:
        if not schema_type or schema_type.lower() in {"any", "jsonobject", "text"}:
            return
        canon = _CANONICAL_PORT_MAP.get(schema_type.lower(), schema_type)
        port_scores[canon] = port_scores.get(canon, 0.0) + amount

    # 1. Score open semantic synonym groups.
    for port_type, synonyms in _PORT_SYNONYMS.items():
        hits = 0.0
        for syn in synonyms:
            if "-" in syn:
                if syn in goal_lower or syn.replace("-", " ") in goal_lower:
                    hits += 2.2
            elif syn in token_set:
                hits += 1.5
            elif len(syn) >= 5 and any(t.startswith(syn[:5]) for t in token_set if len(t) >= 5):
                hits += 0.6
        if hits > 0.0:
            _bump(port_type, hits)

    # 2. Score exact/substring mentions of known semantic port names.
    for p_lower, p_canon in _CANONICAL_PORT_MAP.items():
        if p_lower in {"any", "jsonobject", "text"}:
            continue
        if p_lower in goal_lower.replace(" ", "").replace("_", "").replace("-", ""):
            _bump(p_canon, 3.0)

    # 3. Score live catalog pack descriptions, tags, names, and produced port metadata.
    _weak_catalog_tokens: frozenset[str] = frozenset(
        {
            "brief",
            "summary",
            "report",
            "page",
            "morning",
            "sync",
            "pr",
            "pull",
            "request",
            "merge",
            "verify",
            "check",
            "review",
            "test",
            "tests",
            "change",
            "changes",
            "code",
            "file",
            "files",
            "work",
            "note",
            "notes",
            "draft",
            "status",
            "update",
        }
    )
    goal_len = max(len(token_set), 1)
    for pack in catalog:
        id_name_tags_tokens = set(
            _tokenize(
                " ".join(
                    [
                        pack.pack_id.replace("-", " ").replace("_", " "),
                        pack.name.replace("-", " ").replace("_", " "),
                        " ".join(pack.tags),
                    ]
                )
            )
        )
        desc_tokens = set(_tokenize(f"{pack.category.replace('-', ' ').replace('_', ' ')} {pack.description}"))
        pack_tokens = id_name_tags_tokens | desc_tokens
        overlap = token_set & pack_tokens
        if not overlap:
            continue
        specific_overlap = overlap - _weak_catalog_tokens
        identity_overlap = token_set & id_name_tags_tokens
        # Avoid single weak-token collisions in pack descriptions pulling in unrelated packs.
        if len(overlap) < 2 and not (specific_overlap and identity_overlap):
            continue
        precision = len(overlap) / goal_len
        relevance = (
            len(specific_overlap) * 1.1
            + len(overlap & _weak_catalog_tokens) * 0.25
            + len(identity_overlap & specific_overlap) * 0.6
        ) * (0.6 + 0.4 * precision)
        if relevance < 0.8:
            continue
        for prod in pack.produces:
            prod_tokens = set(
                _tokenize(
                    f"{prod.port.replace('_', ' ')} {prod.schema_type} {prod.description}"
                )
            )
            prod_overlap = len((token_set & prod_tokens) - _weak_catalog_tokens)
            _bump(prod.schema_type, relevance + prod_overlap * 1.2)

    # 4. Select top scoring semantic goal outputs with relative-score pruning.
    ranked_outputs = sorted(
        ((score, p_type) for p_type, score in port_scores.items() if score >= 1.5),
        key=lambda item: (-item[0], item[1]),
    )
    if ranked_outputs:
        top_score = ranked_outputs[0][0]
        min_rel_score = max(1.5, top_score * 0.45)
        goal_outputs: list[str] = [
            p_type for score, p_type in ranked_outputs if score >= min_rel_score
        ]
    else:
        goal_outputs = []

    # If nothing crossed the strong threshold, fall back to the highest non-zero match
    # using the same (-score, port_name) tie-breaking as ranked_outputs.
    if not goal_outputs and port_scores:
        best_port, best_score = min(port_scores.items(), key=lambda kv: (-kv[1], kv[0]))
        if best_score > 0.0:
            goal_outputs.append(best_port)

    # 5. Infer available inputs from repo_root, initial_inputs, and goal phrasing.
    available_inputs: list[str] = []

    def _add_input(port_type: str) -> None:
        canon = _CANONICAL_PORT_MAP.get(port_type.lower(), port_type)
        if canon and canon not in available_inputs:
            available_inputs.append(canon)

    root_path = Path(repo_root)
    if root_path.is_dir():
        _add_input("RepoGraph")
        if (root_path / ".git").exists():
            _add_input("GitState")

    for inp_port in _infer_input_ports_from_mapping(initial_inputs):
        _add_input(inp_port)

    for match in _INPUT_CUE_RE.finditer(goal):
        phrase = re.sub(r"\s+", " ", match.group(1).strip().lower())
        mapped = _INPUT_CUE_TO_PORT.get(phrase)
        if mapped:
            _add_input(mapped)

    return goal_outputs, available_inputs


def _validate_save_slug(save_as: str) -> str:
    """Validate a composition save slug, rejecting empty, path traversal, and invalid chars."""
    if not isinstance(save_as, str):
        raise ValueError("save_as must be a string")  # noqa: TRY004
    raw = save_as.strip()
    if not raw:
        raise ValueError("save_as must not be empty")
    if ".." in raw or "/" in raw or "\\" in raw or os.sep in raw:
        raise ValueError(f"save_as must not contain path separators or traversal: {save_as!r}")
    if os.altsep and os.altsep in raw:
        raise ValueError(f"save_as must not contain path separators: {save_as!r}")
    if not _SAVE_SLUG_RE.match(raw):
        raise ValueError(
            f"Invalid save_as slug {save_as!r}; must match {_SAVE_SLUG_RE.pattern}"
        )
    return raw


_SSDEPOT_SYMBOL_NAMES: tuple[str, ...] = (
    "Compose",
    "Pipe",
    "Branch",
    "FanOut",
    "Judge",
    "Fallback",
    "Fence",
    "Comb",
    "Invoke",
    "DagExecutor",
    "DagManifest",
    "ExecContext",
    "AlgebraicResult",
    "PackRegistry",
    "compile_expr",
    "verify_manifest_static",
)


def _get_ssdepot_symbols() -> dict[str, Any] | None:
    """Lazily resolve ``smartscript_depot`` v0.4.0 Cognitive Algebra symbols.

    Checks ``sys.modules`` / ``importlib`` dynamically on every call so tests
    can cleanly simulate ``smartscript_depot`` absence via
    ``monkeypatch.setitem(sys.modules, "smartscript_depot", None)``.
    First tries ``fractalpus.bridges.ssdepot_v040_adapter``, then falls back
    to importing ``smartscript_depot`` directly. Returns ``None`` when absent.
    """
    # Respect explicit None sentinel in sys.modules for test simulation.
    if "smartscript_depot" in sys.modules and sys.modules["smartscript_depot"] is None:
        return None

    try:
        adapter_mod = sys.modules.get("fractalpus.bridges.ssdepot_v040_adapter")
        if adapter_mod is None:
            adapter_mod = importlib.import_module("fractalpus.bridges.ssdepot_v040_adapter")
        is_avail = getattr(adapter_mod, "is_depot_available", None)
        get_syms = getattr(adapter_mod, "get_depot_symbols", None)
        if callable(is_avail) and callable(get_syms):
            if not is_avail():
                return None
            syms = get_syms()
            if isinstance(syms, Mapping):
                return dict(syms)
    except ImportError:
        pass

    try:
        depot_mod = importlib.import_module("smartscript_depot")
    except ImportError:
        return None
    if depot_mod is None:
        return None

    symbols: dict[str, Any] = {}
    for name in _SSDEPOT_SYMBOL_NAMES:
        val = getattr(depot_mod, name, None)
        if val is not None:
            symbols[name] = val
    return symbols if "compile_expr" in symbols else None


def _is_ssdepot_available() -> bool:
    return _get_ssdepot_symbols() is not None


def _lower_step_to_depot_expr(node: Mapping[str, Any]) -> dict[str, Any]:
    """Lower a single step/node mapping into a canonical ``smartscript_depot`` expr."""
    kind = str(node.get("kind") or "").strip().lower()
    spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
    nid = str(node.get("id") or node.get("node_id") or node.get("pack_id") or "step").strip()
    pack_id = str(node.get("pack_id") or nid).strip()

    if kind == "jev_s1":
        expr: dict[str, Any] = {
            "op": "judge",
            "wire_type": str(spec.get("wire_type") or "choice"),
            "prompt": str(spec.get("prompt") or f"Verify {nid}"),
        }
        if spec.get("sanitizes_taint"):
            return {
                "op": "pipe",
                "steps": [
                    {"op": "fence", "variant": "airlock", "label": "untrusted_external"},
                    expr,
                ],
            }
        return expr

    base_expr: dict[str, Any] = {
        "op": "compose",
        "variant": "call",
        "ref": pack_id,
    }
    if str(spec.get("taint") or node.get("taint") or "") == "untrusted_external":
        return {
            "op": "pipe",
            "steps": [
                base_expr,
                {"op": "fence", "variant": "airlock", "label": "untrusted_external"},
            ],
        }
    return base_expr


def _topo_layers_from_nodes(nodes: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """Compute topological layers from a sequence of node/step mappings."""
    by_id: dict[str, Mapping[str, Any]] = {}
    deps_by_id: dict[str, list[str]] = {}
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise ValueError(f"nodes[{idx}] must be a mapping")  # noqa: TRY004
        nid = str(node.get("id") or node.get("node_id") or node.get("pack_id") or "").strip()
        if not nid:
            raise ValueError(f"nodes[{idx}] is missing a non-empty id")
        if nid in by_id:
            raise ValueError(f"Duplicate node id: {nid!r}")
        by_id[nid] = node
        deps_raw = node.get("depends_on")
        if deps_raw is None:
            deps_by_id[nid] = []
        elif isinstance(deps_raw, (list, tuple)):
            deps_by_id[nid] = [str(d).strip() for d in deps_raw if str(d).strip()]
        else:
            raise ValueError(f"node {nid!r} 'depends_on' must be a list or tuple")

    if not by_id:
        return []

    in_degree: dict[str, int] = {nid: 0 for nid in by_id}
    children: dict[str, list[str]] = {nid: [] for nid in by_id}
    for nid, deps in deps_by_id.items():
        for dep in deps:
            if dep not in by_id:
                raise ValueError(f"node {nid!r} depends on unknown node id: {dep!r}")
            in_degree[nid] += 1
            children[dep].append(nid)

    frontier = sorted(nid for nid, deg in in_degree.items() if deg == 0)
    layers: list[list[Mapping[str, Any]]] = []
    visited: set[str] = set()
    while frontier:
        layers.append([by_id[nid] for nid in frontier])
        next_frontier: list[str] = []
        for nid in frontier:
            visited.add(nid)
            for child in children[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_frontier.append(child)
        frontier = sorted(next_frontier)

    # Fail closed if any nodes were not reached (dependency cycle).
    remaining = [nid for nid in by_id if nid not in visited]
    if remaining:
        raise graphlib.CycleError(
            f"Dependency cycle detected among nodes: {sorted(remaining)}",
            sorted(remaining),
        )
    return layers


def build_plan_depot_expr(plan_or_manifest: CompositionPlan | Mapping[str, Any]) -> dict[str, Any]:
    """Lower a :class:`CompositionPlan` or manifest dict into canonical ``smartscript_depot`` expr.

    Produces a dict accepted by ``smartscript_depot.compile_expr(...)``:
    - ``pipe`` with ``steps`` across topological layers
    - ``fanout`` with ``branches`` for parallel multi-node layers
    - ``compose`` for pack steps, ``judge`` for ``jev_s1`` nodes, and ``fence`` for taint boundaries
    """
    layer_exprs: list[dict[str, Any]] = []

    if isinstance(plan_or_manifest, CompositionPlan):
        node_map = {n.node_id: n for n in plan_or_manifest.nodes}
        for layer in plan_or_manifest.layers:
            present = [node_map[nid] for nid in layer if nid in node_map]
            if not present:
                continue
            step_exprs = [
                {"op": "compose", "variant": "call", "ref": n.pack_id}
                for n in present
            ]
            if len(step_exprs) == 1:
                layer_exprs.append(step_exprs[0])
            else:
                layer_exprs.append({"op": "fanout", "branches": step_exprs})
    elif isinstance(plan_or_manifest, Mapping):
        if isinstance(plan_or_manifest.get("expr"), Mapping):
            return dict(plan_or_manifest["expr"])
        nodes_raw = plan_or_manifest.get("nodes")
        if nodes_raw is None:
            nodes_raw = plan_or_manifest.get("steps")
        if nodes_raw is None:
            nodes_raw = []
        if not isinstance(nodes_raw, (list, tuple)):
            raise ValueError("plan_or_manifest 'nodes'/'steps' must be a list or tuple")  # noqa: TRY004
        for idx, item in enumerate(nodes_raw):
            if not isinstance(item, Mapping):
                raise ValueError(f"nodes[{idx}] must be a mapping")  # noqa: TRY004
        nodes = list(nodes_raw)
        layers_raw = plan_or_manifest.get("layers")
        if isinstance(layers_raw, list) and layers_raw and nodes:
            by_id = {
                str(n.get("id") or n.get("node_id") or n.get("pack_id") or "").strip(): n
                for n in nodes
            }
            for layer in layers_raw:
                if not isinstance(layer, (list, tuple)):
                    continue
                present = [by_id[str(nid)] for nid in layer if str(nid) in by_id]
                if not present:
                    continue
                step_exprs = [_lower_step_to_depot_expr(n) for n in present]
                if len(step_exprs) == 1:
                    layer_exprs.append(step_exprs[0])
                else:
                    layer_exprs.append({"op": "fanout", "branches": step_exprs})
        else:
            for layer_nodes in _topo_layers_from_nodes(nodes):
                step_exprs = [_lower_step_to_depot_expr(n) for n in layer_nodes]
                if len(step_exprs) == 1:
                    layer_exprs.append(step_exprs[0])
                else:
                    layer_exprs.append({"op": "fanout", "branches": step_exprs})
    else:
        raise ValueError("plan_or_manifest must be a CompositionPlan or mapping")  # noqa: TRY004

    if not layer_exprs:
        return {"op": "compose", "variant": "call", "ref": "noop"}
    if len(layer_exprs) == 1:
        return layer_exprs[0]
    return {"op": "pipe", "steps": layer_exprs}


def validate_manifest_via_ssdepot(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a ``smartscript.v2`` manifest via ``smartscript_depot`` when installed.

    Falls back cleanly to sterile validation (``calls_ssdepot: False``) ONLY
    when ``smartscript_depot`` is absent.
    """
    errors: list[str] = []
    if not isinstance(manifest, Mapping):
        return {
            "ok": False,
            "calls_ssdepot": False,
            "errors": ["manifest must be a mapping"],
            "expr_compiled": False,
            "static_verified": False,
        }

    symbols = _get_ssdepot_symbols()
    if symbols is None:
        return {
            "ok": True,
            "calls_ssdepot": False,
            "errors": [],
            "expr_compiled": False,
            "static_verified": False,
            "reason": "smartscript_depot_unavailable",
        }

    expr_compiled = False
    static_verified = False
    dag_manifest_cls = symbols.get("DagManifest")
    compile_expr_fn = symbols.get("compile_expr")
    verify_static_fn = symbols.get("verify_manifest_static")

    depot_manifest: Any = dict(manifest)
    if dag_manifest_cls is not None and hasattr(dag_manifest_cls, "from_dict"):
        try:
            depot_manifest = dag_manifest_cls.from_dict(dict(manifest))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"DagManifest.from_dict failed: {type(exc).__name__}: {exc}")

    expr = manifest.get("expr")
    if expr is None:
        try:
            expr = build_plan_depot_expr(manifest)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"build_plan_depot_expr failed: {type(exc).__name__}: {exc}")
            expr = None

    if isinstance(expr, Mapping) and callable(compile_expr_fn):
        try:
            compile_expr_fn(dict(expr))
            expr_compiled = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"compile_expr failed: {type(exc).__name__}: {exc}")

    if callable(verify_static_fn):
        try:
            report = verify_static_fn(depot_manifest)
            static_verified = bool(getattr(report, "ok", True))
            if not static_verified:
                rep_errors = getattr(report, "errors", None) or getattr(report, "violations", None)
                if isinstance(rep_errors, (list, tuple)):
                    errors.extend(str(e) for e in rep_errors)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"verify_manifest_static failed: {type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "calls_ssdepot": True,
        "errors": errors,
        "expr_compiled": expr_compiled,
        "static_verified": static_verified,
    }


def execute_plan_via_ssdepot(
    plan: CompositionPlan,
    *,
    pack_registry: Mapping[str, Any] | None = None,
    initial_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a :class:`CompositionPlan` through ``smartscript_depot`` when installed.

    Builds a ``Pipe`` / ``FanOut`` / ``Invoke`` combinator DAG executed against
    an ``ExecContext`` when ``smartscript_depot`` is available
    (``calls_ssdepot: True``). Falls back cleanly to :func:`_run_plan_local`
    (``calls_ssdepot: False``) ONLY when ``smartscript_depot`` is absent.
    """
    symbols = _get_ssdepot_symbols()
    if symbols is None:
        local_res = _run_plan_local(
            plan,
            pack_registry=pack_registry,
            initial_inputs=initial_inputs,
        )
        local_res["calls_ssdepot"] = False
        return local_res

    invoke_cls = symbols.get("Invoke")
    pipe_fn = symbols.get("Pipe")
    fanout_fn = symbols.get("FanOut")
    exec_ctx_cls = symbols.get("ExecContext")

    if not all(callable(x) for x in (invoke_cls, pipe_fn, fanout_fn, exec_ctx_cls)):
        local_res = _run_plan_local(
            plan,
            pack_registry=pack_registry,
            initial_inputs=initial_inputs,
        )
        local_res["calls_ssdepot"] = False
        return local_res

    t0 = time.perf_counter()
    registry = dict(pack_registry or {})
    inputs = dict(initial_inputs or {})
    node_map = {n.node_id: n for n in plan.nodes}
    outputs_by_node: dict[str, Any] = {}
    node_receipts: list[dict[str, Any]] = []
    overall_ok = True

    def _resolve_bindings(bindings: Mapping[str, Any]) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for port, ref in bindings.items():
            if isinstance(ref, str) and ref.startswith("$input."):
                resolved[port] = inputs.get(ref[len("$input.") :])
            elif isinstance(ref, str) and ref.startswith("$"):
                src_spec = ref[1:]
                if "." in src_spec:
                    src_node, src_port = src_spec.split(".", 1)
                    src_out = outputs_by_node.get(src_node)
                    resolved[port] = (
                        src_out[src_port]
                        if isinstance(src_out, Mapping) and src_port in src_out
                        else src_out
                    )
                else:
                    resolved[port] = outputs_by_node.get(src_spec)
            else:
                resolved[port] = ref
        return resolved

    def _make_node_comb(node_id: str) -> Any:
        node = node_map[node_id]

        def _run_node(payload: Any = None, *_args: Any, **_kwargs: Any) -> Any:
            nonlocal overall_ok
            handler = registry.get(node.pack_id) or registry.get(node.node_id)
            if not callable(handler):
                overall_ok = False
                node_receipts.append(
                    {
                        "node_id": node_id,
                        "pack_id": node.pack_id,
                        "status": "error",
                        "error": f"No callable registered for pack {node.pack_id!r}",
                        "latency_ms": 0.0,
                    }
                )
                return None
            bound = _resolve_bindings(node.input_bindings)
            ns = time.perf_counter()
            try:
                try:
                    out = handler(bound)
                except TypeError:
                    out = handler(**bound)
                elapsed_ms = round((time.perf_counter() - ns) * 1000.0, 3)
                outputs_by_node[node_id] = out
                node_receipts.append(
                    {
                        "node_id": node_id,
                        "pack_id": node.pack_id,
                        "status": "ok",
                        "latency_ms": elapsed_ms,
                    }
                )
                return out
            except Exception as exc:  # noqa: BLE001
                overall_ok = False
                elapsed_ms = round((time.perf_counter() - ns) * 1000.0, 3)
                node_receipts.append(
                    {
                        "node_id": node_id,
                        "pack_id": node.pack_id,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                        "latency_ms": elapsed_ms,
                    }
                )
                return None

        return invoke_cls("local", fn=_run_node)

    layer_combs: list[Any] = []
    for layer in plan.layers:
        present = [nid for nid in layer if nid in node_map]
        if not present:
            continue
        comb = _make_node_comb(present[0])
        for nid in present[1:]:
            comb = fanout_fn(comb, _make_node_comb(nid))
        layer_combs.append(comb)

    ctx = exec_ctx_cls(inputs=inputs)
    if layer_combs:
        pipeline = layer_combs[0]
        for next_comb in layer_combs[1:]:
            pipeline = pipe_fn(pipeline, next_comb)
        pipeline.fn(inputs, ctx)

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": overall_ok,
        "calls_ssdepot": True,
        "plan_id": plan.plan_id,
        "layers_executed": len(plan.layers),
        "node_receipts": node_receipts,
        "outputs": outputs_by_node,
        "total_latency_ms": total_ms,
    }


def _validate_manifest_dag(manifest: Mapping[str, Any]) -> None:
    """Validate ``smartscript.v2`` manifest schema and acyclicity via ``TopologicalSorter``."""
    if not isinstance(manifest, Mapping):
        raise ValueError("Composition manifest must be a mapping")  # noqa: TRY004
    schema_version = manifest.get("schema_version")
    if schema_version != PLAN_SCHEMA_VERSION:
        raise ValueError(
            f"Expected schema_version {PLAN_SCHEMA_VERSION!r}, got {schema_version!r}"
        )
    steps = manifest.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Composition manifest must contain a 'steps' list")  # noqa: TRY004

    step_ids: set[str] = set()
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise ValueError(f"steps[{idx}] must be a mapping")  # noqa: TRY004
        sid = str(step.get("id") or step.get("node_id") or "").strip()
        if not sid:
            raise ValueError(f"steps[{idx}] is missing a non-empty 'id'")
        if sid in step_ids:
            raise ValueError(f"Duplicate step id in manifest: {sid!r}")
        step_ids.add(sid)

    for step in steps:
        sid = str(step.get("id") or step.get("node_id") or "").strip()
        deps_raw = step.get("depends_on") or ()
        if not isinstance(deps_raw, (list, tuple)):
            raise ValueError(f"step {sid!r} 'depends_on' must be a list")  # noqa: TRY004
        deps = [str(d).strip() for d in deps_raw if str(d).strip()]
        unknown = [d for d in deps if d not in step_ids]
        if unknown:
            raise ValueError(f"step {sid!r} depends on unknown step(s): {unknown}")
        sorter.add(sid, *deps)

    # Raises graphlib.CycleError if any cycle exists.
    list(sorter.static_order())

    if "edges" in manifest:
        edges = manifest["edges"]
        if not isinstance(edges, (list, tuple)):
            raise ValueError("Composition manifest 'edges' must be a list or tuple")
        for idx, edge in enumerate(edges):
            if not isinstance(edge, Mapping):
                raise ValueError(f"edges[{idx}] must be a mapping")  # noqa: TRY004
            src = str(edge.get("from_node") or "").strip()
            dst = str(edge.get("to_node") or "").strip()
            if src and src != "__input__" and src not in step_ids:
                raise ValueError(f"edges[{idx}] references unknown from_node: {src!r}")
            if dst and dst != "__input__" and dst not in step_ids:
                raise ValueError(f"edges[{idx}] references unknown to_node: {dst!r}")

    if "layers" in manifest and manifest["layers"] is not None:
        layers = manifest["layers"]
        if not isinstance(layers, (list, tuple)):
            raise ValueError("Composition manifest 'layers' must be a list or tuple")
        for l_idx, layer in enumerate(layers):
            if not isinstance(layer, (list, tuple)):
                raise ValueError(f"layers[{l_idx}] must be a list or tuple")  # noqa: TRY004
            for nid in layer:
                nid_str = str(nid).strip() if isinstance(nid, str) else ""
                if not nid_str or nid_str not in step_ids:
                    raise ValueError(
                        f"layers[{l_idx}] references unknown step id: {nid!r}"
                    )


def seal_smartscript_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *manifest* with a canonical ``content_sha256`` seal."""
    sealed = dict(manifest)
    payload = {k: v for k, v in sealed.items() if k != "content_sha256"}
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    sealed["content_sha256"] = hashlib.sha256(canonical).hexdigest()
    return sealed


def verify_smartscript_manifest_seal(manifest: Mapping[str, Any]) -> bool:
    """Return True iff *manifest* carries a valid ``content_sha256`` seal."""
    if not isinstance(manifest, Mapping):
        return False
    recorded = manifest.get("content_sha256")
    if not isinstance(recorded, str) or not recorded.strip():
        return False
    payload = {k: v for k, v in manifest.items() if k != "content_sha256"}
    try:
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return False
    expected = hashlib.sha256(canonical).hexdigest()
    return hmac.compare_digest(recorded, expected)


def compose_motifs_to_smartscript_v2(
    motifs_or_candidates: Sequence[Mapping[str, Any]],
    *,
    workflow_id: str = "motif_composed_v2",
    description: str | None = None,
) -> dict[str, Any]:
    """Compose raw motifs or graduation candidates into a sealed ``smartscript.v2`` DAG."""
    slug = _validate_save_slug(workflow_id)
    steps: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    layers_by_idx: dict[int, list[str]] = {}

    for m_idx, item in enumerate(motifs_or_candidates):
        if not isinstance(item, Mapping):
            raise ValueError(f"motifs_or_candidates[{m_idx}] must be a mapping")  # noqa: TRY004
        tokens: list[str] = []
        raw_ngram = item.get("ngram")
        if isinstance(raw_ngram, Sequence) and not isinstance(raw_ngram, (str, bytes)):
            tokens = [str(tok).strip() for tok in raw_ngram if str(tok).strip()]
        if not tokens and isinstance(item.get("manifest_stub"), Mapping):
            stub_steps = item["manifest_stub"].get("steps")
            if isinstance(stub_steps, Sequence) and not isinstance(stub_steps, (str, bytes)):
                for st in stub_steps:
                    if isinstance(st, Mapping):
                        tok = str(
                            st.get("payload") or st.get("pack_id") or st.get("id") or ""
                        ).strip()
                        if tok:
                            tokens.append(tok)
        if not tokens:
            continue

        for s_idx, token in enumerate(tokens):
            step_id = f"m{m_idx}_s{s_idx}"
            prev_id = f"m{m_idx}_s{s_idx - 1}" if s_idx > 0 else None
            depends_on = [prev_id] if prev_id is not None else []
            steps.append(
                {
                    "id": step_id,
                    "pack_id": token,
                    "kind": "noop",
                    "layer": s_idx,
                    "depends_on": depends_on,
                    "payload": token,
                    "command": "",
                    "consumes": [],
                    "produces": [],
                    "inputs": {},
                    "cost_tier": "s0_deterministic",
                    "estimated_cost_usd": 0.0,
                    "estimated_latency_ms": 1.0,
                }
            )
            if prev_id is not None:
                edges.append(
                    {
                        "from_node": prev_id,
                        "to_node": step_id,
                        "port": "sequence",
                    }
                )
            layers_by_idx.setdefault(s_idx, []).append(step_id)

    if not steps:
        raise ValueError("No valid motif steps could be extracted")

    layers = [layers_by_idx[idx] for idx in sorted(layers_by_idx)]
    manifest: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "id": slug,
        "name": slug,
        "workflow_id": slug,
        "description": description
        or f"Auto-composed SmartScript v2 from {len(motifs_or_candidates)} motif(s)",
        "strategy": "motif_s0_auto_composed",
        "steps": steps,
        "edges": edges,
        "layers": layers,
        "goal_outputs": [],
        "available_inputs": [],
        "unsatisfied_outputs": [],
        "estimates": {
            "cost_usd": 0.0,
            "latency_ms": float(len(steps)),
            "solve_ms": 0.0,
        },
    }
    _validate_manifest_dag(manifest)
    from fractalpus.smartscripts.blood_runner_bridge import validate_smartscript_dag

    bridge_check = validate_smartscript_dag(manifest)
    if not bridge_check.get("ok"):
        raise ValueError(
            f"Blood runner DAG validation failed: {bridge_check.get('error') or bridge_check.get('error_code')}"
        )
    manifest.setdefault("expr", build_plan_depot_expr(manifest))
    return seal_smartscript_manifest(manifest)


def _composition_manifest_path(save_as: str, store_dir: Path | str) -> Path:
    slug = _validate_save_slug(save_as)
    return Path(store_dir) / "compositions" / f"{slug}.smartscript.json"


def crystallize_composition(
    plan: CompositionPlan | Mapping[str, Any],
    save_as: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    overwrite: bool = False,
    description: str | None = None,
) -> Path:
    """Validate and atomically save a ``smartscript.v2`` composition manifest.

    Refuses to overwrite an existing file unless ``overwrite=True``
    (raises :class:`FileExistsError`).
    """
    slug = _validate_save_slug(save_as)
    if isinstance(plan, CompositionPlan):
        manifest = plan.to_manifest(name=slug, description=description)
    elif isinstance(plan, Mapping):
        if "steps" in plan and "schema_version" in plan:
            manifest = dict(plan)
            manifest.setdefault("id", slug)
            manifest.setdefault("name", slug)
            if description is not None:
                manifest["description"] = description
        else:
            # Support raw CompositionPlan.to_dict() shape with `nodes`/`edges`.
            nodes = plan.get("nodes") or []
            edges = plan.get("edges") or []
            deps_by_node: dict[str, list[str]] = {}
            for idx, node in enumerate(nodes):
                if not isinstance(node, Mapping):
                    raise ValueError(f"nodes[{idx}] must be a mapping")  # noqa: TRY004
                nid = str(node.get("node_id") or node.get("id") or node.get("pack_id") or "").strip()
                if nid:
                    deps_by_node[nid] = []
            for idx, edge in enumerate(edges):
                if not isinstance(edge, Mapping):
                    raise ValueError(f"edges[{idx}] must be a mapping")  # noqa: TRY004
                src = str(edge.get("from_node") or "").strip()
                dst = str(edge.get("to_node") or "").strip()
                if src and src != "__input__" and dst in deps_by_node and src not in deps_by_node[dst]:
                    deps_by_node[dst].append(src)
            steps = []
            for node in nodes:
                nid = str(node.get("node_id") or node.get("id") or node.get("pack_id") or "").strip()
                raw_layer = node.get("layer", 0)
                if isinstance(raw_layer, bool) or not isinstance(raw_layer, int) or raw_layer < 0:
                    raise ValueError(
                        f"node {nid!r} 'layer' must be a non-negative integer, got {raw_layer!r}"
                    )
                steps.append(
                    {
                        "id": nid,
                        "pack_id": str(node.get("pack_id") or nid),
                        "layer": raw_layer,
                        "depends_on": deps_by_node.get(nid, []),
                        "consumes": list(node.get("consumes") or []),
                        "produces": list(node.get("produces") or []),
                        "inputs": dict(node.get("input_bindings") or node.get("inputs") or {}),
                        "cost_tier": str(node.get("cost_tier") or "s0_deterministic"),
                        "estimated_cost_usd": _require_finite_float(
                            node.get("estimated_cost_usd"), "estimated_cost_usd", default=0.0
                        ),
                        "estimated_latency_ms": _require_finite_float(
                            node.get("estimated_latency_ms"), "estimated_latency_ms", default=25.0
                        ),
                    }
                )
            manifest = {
                "schema_version": str(plan.get("schema_version") or PLAN_SCHEMA_VERSION),
                "id": slug,
                "name": slug,
                "description": description or f"Crystallized composition {slug}",
                "strategy": str(plan.get("strategy") or "composed"),
                "goal_outputs": list(plan.get("goal_outputs") or []),
                "available_inputs": list(plan.get("available_inputs") or []),
                "unsatisfied_outputs": list(plan.get("unsatisfied_outputs") or []),
                "layers": [list(layer) for layer in (plan.get("layers") or [])],
                "edges": [dict(e) for e in edges],
                "steps": steps,
                "estimates": {
                    "cost_usd": _require_finite_float(
                        plan.get("estimated_cost_usd"), "cost_usd", default=0.0
                    ),
                    "latency_ms": _require_finite_float(
                        plan.get("estimated_latency_ms"), "latency_ms", default=0.0
                    ),
                    "solve_ms": _require_finite_float(
                        plan.get("solve_ms"), "solve_ms", default=0.0
                    ),
                },
            }
    else:
        raise ValueError("plan must be a CompositionPlan or mapping")  # noqa: TRY004

    _validate_manifest_dag(manifest)
    manifest.setdefault("expr", build_plan_depot_expr(manifest))
    depot_check = validate_manifest_via_ssdepot(manifest)
    if depot_check.get("calls_ssdepot") and not depot_check.get("ok"):
        raise ValueError(f"ssdepot manifest validation denied: {depot_check.get('errors')}")
    manifest = seal_smartscript_manifest(manifest)

    target = _composition_manifest_path(slug, store_dir)
    if target.exists() and not overwrite:
        raise FileExistsError(
            f"Composition {slug!r} already exists at {target}; pass overwrite=True to replace it."
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{slug}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def load_crystallized_composition(
    save_as: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
) -> dict[str, Any]:
    """Load and validate a previously crystallized ``smartscript.v2`` composition."""
    target = _composition_manifest_path(save_as, store_dir)
    if not target.is_file():
        raise FileNotFoundError(f"Crystallized composition not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Crystallized composition must be a JSON object: {target}")  # noqa: TRY004
    if "content_sha256" in data and not verify_smartscript_manifest_seal(data):
        raise ValueError("Crystallized composition SHA-256 seal mismatch")
    _validate_manifest_dag(data)
    depot_check = validate_manifest_via_ssdepot(data)
    if depot_check.get("calls_ssdepot") and not depot_check.get("ok"):
        raise ValueError(f"ssdepot manifest validation denied: {depot_check.get('errors')}")
    return data


def _resolve_execute_composition_fn() -> Callable[..., Any] | None:
    """Lazily resolve ``composer_runtime.execute_composition`` if present."""
    try:
        from fractalpus.smartscripts.composer_runtime import execute_composition
    except ImportError:
        return None
    return execute_composition if callable(execute_composition) else None


def _run_plan_local(
    plan: CompositionPlan,
    *,
    pack_registry: Mapping[str, Any] | None = None,
    initial_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a :class:`CompositionPlan` in parallel topological layers.

    Fail-closed on missing pack callables in *pack_registry* (never fabricates
    mock outputs).
    """
    t0 = time.perf_counter()
    registry = dict(pack_registry or {})
    inputs = dict(initial_inputs or {})
    node_map = {n.node_id: n for n in plan.nodes}
    outputs_by_node: dict[str, Any] = {}
    node_receipts: list[dict[str, Any]] = []

    def _resolve_bindings(bindings: Mapping[str, Any]) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for port, ref in bindings.items():
            if isinstance(ref, str) and ref.startswith("$input."):
                inp_key = ref[len("$input.") :]
                resolved[port] = inputs.get(inp_key)
            elif isinstance(ref, str) and ref.startswith("$"):
                src_spec = ref[1:]
                if "." in src_spec:
                    src_node, src_port = src_spec.split(".", 1)
                    src_out = outputs_by_node.get(src_node)
                    if isinstance(src_out, Mapping) and src_port in src_out:
                        resolved[port] = src_out[src_port]
                    else:
                        resolved[port] = src_out
                else:
                    resolved[port] = outputs_by_node.get(src_spec)
            else:
                resolved[port] = ref
        return resolved

    def _invoke_node(node_id: str) -> tuple[str, dict[str, Any], Any]:
        node = node_map[node_id]
        handler = registry.get(node.pack_id) or registry.get(node.node_id)
        if not callable(handler):
            return (
                node_id,
                {
                    "node_id": node_id,
                    "pack_id": node.pack_id,
                    "status": "error",
                    "error": f"No callable registered for pack {node.pack_id!r}",
                    "latency_ms": 0.0,
                },
                None,
            )
        bound = _resolve_bindings(node.input_bindings)
        ns = time.perf_counter()
        try:
            try:
                result = handler(bound)
            except TypeError:
                result = handler(**bound)
            elapsed_ms = round((time.perf_counter() - ns) * 1000.0, 3)
            return (
                node_id,
                {
                    "node_id": node_id,
                    "pack_id": node.pack_id,
                    "status": "ok",
                    "latency_ms": elapsed_ms,
                },
                result,
            )
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = round((time.perf_counter() - ns) * 1000.0, 3)
            return (
                node_id,
                {
                    "node_id": node_id,
                    "pack_id": node.pack_id,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "latency_ms": elapsed_ms,
                },
                None,
            )

    overall_ok = True
    for layer in plan.layers:
        present = [nid for nid in layer if nid in node_map]
        if not present:
            continue
        if len(present) == 1:
            nid, receipt, out = _invoke_node(present[0])
            node_receipts.append(receipt)
            if receipt["status"] == "ok":
                outputs_by_node[nid] = out
            else:
                overall_ok = False
        else:
            with ThreadPoolExecutor(max_workers=len(present)) as pool:
                futures = [pool.submit(_invoke_node, nid) for nid in present]
                for fut in as_completed(futures):
                    nid, receipt, out = fut.result()
                    node_receipts.append(receipt)
                    if receipt["status"] == "ok":
                        outputs_by_node[nid] = out
                    else:
                        overall_ok = False
        if not overall_ok:
            break

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": overall_ok,
        "plan_id": plan.plan_id,
        "layers_executed": len(plan.layers),
        "node_receipts": node_receipts,
        "outputs": outputs_by_node,
        "total_latency_ms": total_ms,
    }


def _maybe_run_jev_s1(
    goal: str,
    plans: list[CompositionPlan],
    *,
    use_jev: bool,
) -> tuple[list[CompositionPlan], dict[str, Any]]:
    """Optionally rank/verify candidate plans via hosted ``jev-1.16.0`` (honest fallback)."""
    if not use_jev:
        return plans, {
            "jev_used": False,
            "jev_model": None,
            "jev_reason": "disabled_by_caller",
        }
    if not _has_jev_api_key():
        return plans, {
            "jev_used": False,
            "jev_model": None,
            "jev_reason": "unkeyed_offline_s0_fallback",
        }
    if not plans:
        return plans, {
            "jev_used": False,
            "jev_model": None,
            "jev_reason": "no_candidate_plans",
        }

    gate = ConformalGate(act_threshold=0.80, hold_threshold=0.40)
    plan_summaries = {
        p.plan_id: f"strategy={p.strategy}; packs={[n.pack_id for n in p.nodes]}; unsatisfied={p.unsatisfied_outputs}"
        for p in plans
    }
    questions = [
        {
            "id": "best_plan",
            "type": "choice",
            "instructions": (
                "Which candidate SmartScript composition plan best satisfies the user's goal?"
            ),
            "criteria": plan_summaries,
        },
        {
            "id": "goal_satisfied",
            "type": "noul",
            "instructions": (
                "Does the top candidate composition plan completely satisfy the user's goal?"
            ),
        },
    ]
    try:
        decision = ask_s1_pack(
            {"goal": goal, "plans": plan_summaries},
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.smartscripts.auto_composer",
            pool_size=len(plans) if len(plans) > 1 else 2,
            conformal_gate=gate,
        )
    except Exception as exc:  # noqa: BLE001
        return plans, {
            "jev_used": False,
            "jev_model": None,
            "jev_reason": f"error_fallback:{type(exc).__name__}",
        }

    if decision.status != "ok" or decision.answer is None:
        return plans, {
            "jev_used": False,
            "jev_model": None,
            "jev_reason": f"error_fallback:{decision.skipped_reason or decision.error or decision.status}",
        }

    tri_state = decide_tri_state(decision, conformal_gate=gate)
    reordered = list(plans)
    chosen_id: str | None = None
    ans = decision.answer
    if isinstance(ans, Mapping):
        best_entry = ans.get("best_plan")
        if isinstance(best_entry, Mapping):
            raw_choice = best_entry.get("choice") or best_entry.get("answer")
            if isinstance(raw_choice, str) and raw_choice in plan_summaries:
                chosen_id = raw_choice
        elif isinstance(best_entry, str) and best_entry in plan_summaries:
            chosen_id = best_entry

    if chosen_id is not None:
        reordered.sort(key=lambda p: 0 if p.plan_id == chosen_id else 1)

    return reordered, {
        "jev_used": True,
        "jev_model": decision.answered_model or HOSTED_JEV_MODEL_ID,
        "jev_reason": "ok",
        "jev_tri_state": tri_state,
        "jev_chosen_plan_id": chosen_id,
        "jev_latency_ms": decision.latency_ms,
        "jev_cost_usd": decision.estimated_cost_usd,
    }


def _maybe_run_openrouter_s2(
    goal: str,
    best_plan: CompositionPlan | None,
    catalog: Sequence[PackPortNode],
    *,
    inferred_goals: list[str],
    use_s2: bool,
    jev_tri_state: str | None = None,
    s2_client: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Optionally invoke OpenRouter ``:floor`` S2 planner when keyed and needed."""
    if not use_s2:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": "disabled_by_caller",
        }

    jev_escalated = str(jev_tri_state or "").strip().lower() == "escalate"
    needs_s2 = (
        jev_escalated
        or best_plan is None
        or not best_plan.nodes
        or bool(best_plan.unsatisfied_outputs)
        or _requests_novel_planning(goal)
    )
    if not needs_s2:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": "s0_sufficient",
        }

    if s2_client is None and not _has_openrouter_api_key():
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": "unkeyed_offline_s0_fallback",
        }

    catalog_brief = [
        {
            "pack_id": p.pack_id,
            "description": p.description,
            "produces": [pr.schema_type for pr in p.produces],
            "consumes": [cs.schema_type for cs in p.consumes],
        }
        for p in catalog
    ]
    prompt = json.dumps(
        {
            "goal": goal,
            "inferred_goals": inferred_goals,
            "unsatisfied_outputs": best_plan.unsatisfied_outputs if best_plan else inferred_goals,
            "jev_tri_state": jev_tri_state,
            "available_packs": catalog_brief,
            "task": (
                "Suggest a tight surgical set of semantic goal_outputs (port type names) or "
                "ordered pack_ids to satisfy the goal. Respond with JSON object: "
                "{\"suggested_outputs\": [...], \"suggested_packs\": [...], \"notes\": \"...\"}."
            ),
        },
        ensure_ascii=False,
    )
    try:
        client = (
            s2_client
            if s2_client is not None
            else OpenRouterClient(
                fast_model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                auto_provider_routing=True,
                fail_open=True,
                allow_registry_fallback=False,
            )
        )
        system_msg = "You are a concise SmartScript DAG planner. Return valid JSON only."
        if hasattr(client, "ask_json") and callable(client.ask_json):
            res = client.ask_json(
                prompt,
                system=system_msg,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                fast=True,
                temperature=0.0,
            )
        elif hasattr(client, "complete") and callable(client.complete):
            res = client.complete(
                prompt,
                system=system_msg,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                temperature=0.0,
            )
        elif hasattr(client, "chat") and callable(client.chat):
            res = client.chat(
                prompt,
                system=system_msg,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                temperature=0.0,
            )
        elif callable(client):
            res = client(
                prompt,
                system=system_msg,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                temperature=0.0,
            )
        else:
            return None, {
                "s2_used": False,
                "s2_model": None,
                "s2_reason": "error_fallback:unsupported_s2_client",
            }
    except Exception as exc:  # noqa: BLE001
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": f"error_fallback:{type(exc).__name__}",
        }

    if isinstance(res, str):
        res_ok, res_text, res_error = bool(res.strip()), res, None
        res_model = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
        res_cache_hit, res_latency_ms, res_cost_usd = False, 0.0, 0.0
    elif isinstance(res, Mapping):
        res_text = str(res.get("text") or res.get("content") or json.dumps(res))
        res_ok = bool(res.get("ok", bool(res_text)))
        res_error = res.get("error")
        res_model = str(res.get("model") or OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL)
        res_cache_hit = bool(res.get("cache_hit", False))
        res_latency_ms = _require_finite_float(res.get("latency_ms"), "latency_ms", default=0.0)
        res_cost_usd = _require_finite_float(
            res.get("estimated_cost_usd"), "estimated_cost_usd", default=0.0
        )
    else:
        res_ok = bool(getattr(res, "ok", False))
        res_text = getattr(res, "text", "") or ""
        res_error = getattr(res, "error", None)
        res_model = getattr(res, "model", None) or OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
        res_cache_hit = bool(getattr(res, "cache_hit", False))
        res_latency_ms = _require_finite_float(
            getattr(res, "latency_ms", 0.0), "latency_ms", default=0.0
        )
        res_cost_usd = _require_finite_float(
            getattr(res, "estimated_cost_usd", 0.0), "estimated_cost_usd", default=0.0
        )

    if not res_ok or not res_text:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": f"error_fallback:{res_error or 'empty_response'}",
        }

    try:
        parsed = json.loads(res_text)
    except json.JSONDecodeError:
        parsed = {"raw_text": res_text}

    return parsed if isinstance(parsed, dict) else {"value": parsed}, {
        "s2_used": True,
        "s2_model": res_model,
        "s2_reason": "jev_s1_escalate" if jev_escalated else "ok",
        "s2_cache_hit": res_cache_hit,
        "s2_latency_ms": res_latency_ms,
        "s2_cost_usd": res_cost_usd,
    }


def _compute_tier_used(jev_used: bool, s2_used: bool) -> str:
    if jev_used and s2_used:
        return "s0+s1+s2"
    if jev_used:
        return "s0+s1"
    if s2_used:
        return "s0+s2"
    return "s0"


def compose_goal(
    goal: str,
    *,
    dry_run: bool = True,
    execute: bool = False,
    save_as: str | None = None,
    overwrite: bool = False,
    store_dir: Path | str = ".ops/smartscripts",
    repo_root: Path | str = ".",
    catalog: Sequence[PackPortNode] | None = None,
    pack_registry: Mapping[str, Any] | None = None,
    use_jev: bool = True,
    use_s2: bool = True,
    s2_client: Any | None = None,
    initial_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a natural-language *goal* into a typed ``smartscript.v2`` DAG plan.

    Always runs S0 deterministically first. Optionally runs hosted Jev S1
    and/or OpenRouter ``:floor`` S2 only when enabled and keyed, with honest
    provenance recording whenever a tier is skipped or fails open.
    """
    t0 = time.perf_counter()
    if execute:
        dry_run = False

    clean_goal = str(goal or "").strip()
    if not clean_goal:
        return {
            "ok": False,
            "goal": clean_goal,
            "dry_run": dry_run,
            "executed": False,
            "tier_used": "s0",
            "provenance": {
                "s0_used": False,
                "jev_used": False,
                "jev_model": None,
                "jev_reason": "empty_goal",
                "s2_used": False,
                "s2_model": None,
                "s2_reason": "empty_goal",
            },
            "inferred_goals": [],
            "inferred_inputs": [],
            "plan": None,
            "alternatives": [],
            "cost_estimate_usd": 0.0,
            "latency_estimate_ms": 0.0,
            "cli_command": "",
            "error": "goal must not be empty",
        }

    # Resolve live catalog if not explicitly supplied.
    active_catalog = list(catalog) if catalog is not None else load_port_catalog()

    # Tier S0: deterministic port inference + backward-chaining DAG solve.
    inferred_goals, inferred_inputs = infer_goal_ports(
        clean_goal,
        active_catalog,
        repo_root=repo_root,
        initial_inputs=initial_inputs,
    )
    plans = find_composition_paths(
        inferred_goals,
        available_inputs=inferred_inputs,
        catalog=active_catalog,
    )

    # Tier S1: optional hosted jev-1.16.0 verification/reranking.
    plans, jev_prov = _maybe_run_jev_s1(clean_goal, plans, use_jev=use_jev)
    best_plan: CompositionPlan | None = plans[0] if plans else None

    # Tier S2: optional OpenRouter :floor planning when unsatisfied, novel, or S1 escalated.
    s2_suggestion, s2_prov = _maybe_run_openrouter_s2(
        clean_goal,
        best_plan,
        active_catalog,
        inferred_goals=inferred_goals,
        use_s2=use_s2,
        jev_tri_state=jev_prov.get("jev_tri_state"),
        s2_client=s2_client,
    )

    # If S2 suggested additional known goal outputs, re-solve deterministically.
    if s2_suggestion and isinstance(s2_suggestion.get("suggested_outputs"), list):
        extra_goals = [
            str(g).strip()
            for g in s2_suggestion["suggested_outputs"]
            if str(g).strip() and str(g).strip() not in inferred_goals
        ]
        if extra_goals:
            merged_goals = [*inferred_goals, *extra_goals]
            res_plans = find_composition_paths(
                merged_goals,
                available_inputs=inferred_inputs,
                catalog=active_catalog,
            )
            if res_plans:
                inferred_goals = merged_goals
                plans = res_plans
                best_plan = plans[0]

    s0_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    tier_used = _compute_tier_used(bool(jev_prov["jev_used"]), bool(s2_prov["s2_used"]))

    calls_ssdepot = _is_ssdepot_available()
    algebra_expr = build_plan_depot_expr(best_plan) if best_plan is not None else None
    plan_dict = best_plan.to_dict() if best_plan is not None else None
    if plan_dict is not None and algebra_expr is not None:
        plan_dict["expr"] = algebra_expr

    provenance: dict[str, Any] = {
        "s0_used": True,
        "s0_latency_ms": s0_elapsed_ms,
        "calls_ssdepot": calls_ssdepot,
        **jev_prov,
        **s2_prov,
    }
    if s2_suggestion is not None:
        provenance["s2_suggestion"] = s2_suggestion

    result: dict[str, Any] = {
        "ok": best_plan is not None,
        "goal": clean_goal,
        "dry_run": dry_run,
        "executed": False,
        "tier_used": tier_used,
        "provenance": provenance,
        "inferred_goals": list(inferred_goals),
        "inferred_inputs": list(inferred_inputs),
        "plan": plan_dict,
        "algebra_expr": algebra_expr,
        "alternatives": [p.to_dict() for p in plans[1:]],
        "cost_estimate_usd": round(best_plan.estimated_cost_usd, 6) if best_plan else 0.0,
        "latency_estimate_ms": round(best_plan.estimated_latency_ms, 3) if best_plan else 0.0,
        "cli_command": best_plan.to_cli_command(goal=clean_goal) if best_plan else "",
    }

    # Optional consent-gated crystallization.
    if save_as is not None and best_plan is not None:
        try:
            saved_path = crystallize_composition(
                best_plan,
                save_as,
                store_dir=store_dir,
                overwrite=overwrite,
                description=clean_goal,
            )
            result["saved_manifest_path"] = str(saved_path)
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"
            return result

    # Optional execution when execute=True.
    if execute and best_plan is not None:
        exec_fn = _resolve_execute_composition_fn()
        try:
            if exec_fn is not None:
                receipt = exec_fn(
                    best_plan,
                    initial_inputs=initial_inputs,
                    catalog=active_catalog,
                    pack_registry=pack_registry,
                    dry_run=dry_run,
                    repo_root=repo_root,
                )
            else:
                receipt = execute_plan_via_ssdepot(
                    best_plan,
                    pack_registry=pack_registry,
                    initial_inputs=initial_inputs,
                )
            if not isinstance(receipt, dict):
                to_dict = getattr(receipt, "to_dict", None)
                receipt = to_dict() if callable(to_dict) else {"result": receipt}
            receipt.setdefault("calls_ssdepot", calls_ssdepot)
            result["executed"] = True
            result["execution_receipt"] = receipt
            if receipt.get("ok") is False:
                result["ok"] = False
                if "error" not in result:
                    result["error"] = "One or more composition steps failed during execution"
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["executed"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"

    return result


# ---------------------------------------------------------------------------
# Active S2 synthesis: Jev question packs & multimodal S0 -> S1 -> S2 DAGs
# ---------------------------------------------------------------------------

_DEFAULT_VERDICT_CRITERIA: dict[str, str] = {
    "proceed": "Evidence supports proceeding safely with the intended action.",
    "hold": "Insufficient evidence or ambiguity; hold for more information.",
    "revise": "Defects or policy issues detected; revise before continuing.",
    "escalate": "High-risk or contradictory signal; escalate to human or S2 review.",
}

_ECOC_CODEBOOK_LINES: dict[str, int] = {
    "PG(2,2)": 7,
    "PG(2,3)": 13,
}

_TAINT_SINK_EFFECT_CLASSES: frozenset[str] = frozenset({"write", "destructive", "mutate", "exec"})


def _normalize_verdict_choices(
    criteria: Mapping[str, str] | Sequence[str] | None,
) -> dict[str, str]:
    if criteria is None:
        return dict(_DEFAULT_VERDICT_CRITERIA)
    if isinstance(criteria, Mapping):
        out = {str(k).strip(): str(v).strip() for k, v in criteria.items() if str(k).strip()}
        return out if len(out) >= 2 else dict(_DEFAULT_VERDICT_CRITERIA)
    if isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
        out = {}
        for item in criteria:
            label = str(item).strip()
            if label:
                out[label] = label
        return out if len(out) >= 2 else dict(_DEFAULT_VERDICT_CRITERIA)
    return dict(_DEFAULT_VERDICT_CRITERIA)


def _coerce_media_attachments(
    media_attachments: Sequence[MultimodalMediaAttachment | Mapping[str, Any] | str | Path] | None,
) -> tuple[MultimodalMediaAttachment, ...]:
    if not media_attachments:
        return ()
    coerced: list[MultimodalMediaAttachment] = []
    for item in media_attachments:
        if isinstance(item, MultimodalMediaAttachment):
            coerced.append(item)
        elif isinstance(item, Mapping):
            coerced.append(MultimodalMediaAttachment(**dict(item)))
        elif isinstance(item, (str, Path)):
            path_obj = Path(item)
            suffix = path_obj.suffix.lower()
            if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
                modality = "image"
            elif suffix in {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}:
                modality = "audio"
            elif suffix in {".mp4", ".mov", ".webm", ".mkv", ".avi"}:
                modality = "video"
            else:
                modality = "text"
            coerced.append(MultimodalMediaAttachment(path=str(path_obj), modality=modality))
        else:
            raise TypeError(f"Unsupported media attachment type: {type(item).__name__}")
    return tuple(coerced)


def _invoke_active_s2(
    *,
    prompt: str,
    s2_handler: Callable[..., Any] | None,
    registry: S2ProviderRegistry | None,
    offline: bool,
    model: str | None,
    attachments: tuple[MultimodalMediaAttachment, ...] = (),
    cwd: str | Path | None = None,
) -> tuple[Any | None, str | None, str]:
    """Invoke an explicitly passed S2 handler or registry when not offline.

    Re-raises :class:`S2PolicyViolationError` so policy failures stay fail-closed.
    Other errors fail open cleanly to ``"deterministic_fallback"``.
    """
    if offline or (s2_handler is None and registry is None):
        return None, None, "deterministic_fallback"

    if s2_handler is not None:
        try:
            response = s2_handler(
                prompt,
                model=model,
                attachments=attachments,
            )
            return response, "s2_handler", "active_s2"
        except S2PolicyViolationError:
            raise
        except Exception:  # noqa: BLE001
            return None, None, "deterministic_fallback"

    if registry is not None:
        try:
            req = MultimodalS2Request(
                prompt=prompt,
                attachments=attachments,
                model=model,
            )
            enforce_pre_dispatch_guards(
                req,
                provider_id="auto_composer",
                model=model,
                supported_modalities=frozenset({"text", "image", "audio", "video"}),
                cwd=cwd,
            )
            if hasattr(registry, "dispatch"):
                response = registry.dispatch(req, model=model)
            elif hasattr(registry, "invoke"):
                response = registry.invoke(req)
            else:
                return None, None, "deterministic_fallback"
            provider_used = (
                str(getattr(response, "provider_id", None) or "registry")
                if response is not None
                else "registry"
            )
            return response, provider_used, "active_s2"
        except S2PolicyViolationError:
            raise
        except Exception:  # noqa: BLE001
            return None, None, "deterministic_fallback"

    return None, None, "deterministic_fallback"


def _packing_plan_to_dict(plan: Any) -> dict[str, Any]:
    if isinstance(plan, Mapping):
        return dict(plan)
    fields: dict[str, Any] = {}
    for key in (
        "num_pools",
        "questions_per_pool",
        "pool_tokens",
        "ref_tokens",
        "estimated_payload_bytes",
        "chunk_payload_bytes",
        "max_payload_bytes",
        "should_chunk",
        "recommended_chunks",
        "estimated_input_tokens",
    ):
        if hasattr(plan, key):
            fields[key] = getattr(plan, key)
    if hasattr(plan, "to_dict") and callable(plan.to_dict):
        try:
            return dict(plan.to_dict())
        except (TypeError, ValueError, AttributeError):
            fields = dict(fields)
    if not fields and hasattr(plan, "__dict__"):
        return dict(plan.__dict__)
    return fields


def _check_camel_ifc(manifest: Mapping[str, Any]) -> list[str]:
    """Verify no write/destructive sink consumes ``untrusted_external`` without a sanitizing gate."""
    nodes_raw = manifest.get("nodes") or []
    nodes_by_id: dict[str, Mapping[str, Any]] = {}
    for node in nodes_raw:
        if isinstance(node, Mapping):
            nid = str(node.get("id") or "").strip()
            if nid:
                nodes_by_id[nid] = node

    def _is_sanitizer(node: Mapping[str, Any]) -> bool:
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        return str(node.get("kind") or "") == "jev_s1" or bool(spec.get("sanitizes_taint"))

    def _has_unsanitized_taint(nid: str, visited: set[str]) -> bool:
        if nid in visited:
            return False
        visited.add(nid)
        node = nodes_by_id.get(nid)
        if node is None:
            return False
        if _is_sanitizer(node):
            return False
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        if str(spec.get("taint") or node.get("taint") or "") == "untrusted_external":
            return True
        for dep in node.get("depends_on") or ():
            if _has_unsanitized_taint(str(dep), visited):
                return True
        return False

    violations: list[str] = []
    for nid, node in nodes_by_id.items():
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        effect_class = str(spec.get("effect_class") or node.get("effect_class") or "").lower()
        if effect_class in _TAINT_SINK_EFFECT_CLASSES:
            for dep in node.get("depends_on") or ():
                if _has_unsanitized_taint(str(dep), set()):
                    violations.append(
                        f"Node {nid!r} (effect_class={effect_class!r}) receives unsanitized "
                        f"untrusted_external data from upstream {dep!r}"
                    )
    return violations


def _check_deopt_policies(manifest: Mapping[str, Any]) -> list[str]:
    """Verify every UI/browser/motor node defines a non-empty mapping ``deopt_policy``."""
    violations: list[str] = []
    for node in manifest.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        nid = str(node.get("id") or "").strip()
        kind = str(node.get("kind") or "").strip()
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        requires_deopt = (
            kind == "ghost_hands_act"
            or spec.get("deopt_policy") is not None
            or bool(spec.get("ui_action"))
            or bool(spec.get("motor_action"))
        )
        if requires_deopt:
            policy = spec.get("deopt_policy")
            if not isinstance(policy, Mapping) or not policy:
                violations.append(
                    f"Node {nid!r} (kind={kind!r}) must define a non-empty mapping 'deopt_policy'"
                )
    return violations


def synthesize_jev_question_pack(
    intent: str,
    *,
    questions: Sequence[Mapping[str, Any]] | None = None,
    criteria: Mapping[str, str] | Sequence[str] | None = None,
    pilot_prevalence: float | None = None,
    ecoc_codebook: str | None = None,
    mad_confidence_min: float = 0.25,
    reverse_choices: bool = True,
    state_assets: Mapping[str, Any] | None = None,
    num_pools: int = 1,
    pool_tokens: int = 1024,
    ref_tokens: int = 0,
    estimated_payload_bytes: int = 0,
    s2_handler: Callable[..., Any] | None = None,
    registry: S2ProviderRegistry | None = None,
    offline: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    """Synthesize a validated, debiased hosted-Jev S1 question pack for ``intent``.

    Enforces ``mad_confidence_min >= 0.25``, validates all wire types strictly
    against ``noul``/``choice``/``score``/``box`` (never ``"json"``), emits
    ``__fwd``/``__rev`` pairs for choice questions when ``reverse_choices=True``,
    gates ECOC codebooks strictly on ``pilot_prevalence < 0.05``, and computes a
    shared-state packing plan.
    """
    mad_confidence_min = _require_finite_float(mad_confidence_min, "mad_confidence_min")
    if mad_confidence_min < 0.25:
        raise ValueError(
            f"mad_confidence_min must be >= 0.25, got {mad_confidence_min!r}"
        )
    if pilot_prevalence is not None:
        pilot_prevalence = _require_finite_float(pilot_prevalence, "pilot_prevalence")
        if not (0.0 <= pilot_prevalence <= 1.0):
            raise ValueError(
                f"pilot_prevalence must be in [0.0, 1.0], got {pilot_prevalence!r}"
            )

    clean_intent = str(intent or "").strip()
    if questions is None:
        choice_criteria = _normalize_verdict_choices(criteria)
        base_questions: list[dict[str, Any]] = [
            {
                "id": "goal_completed_safely",
                "type": "noul",
                "prompt": f"Is the following intent satisfied safely and accurately? Intent: {clean_intent}",
            },
            {
                "id": "verdict",
                "type": "choice",
                "prompt": f"Choose the safest next-step verdict for: {clean_intent}",
                "choices": list(choice_criteria.keys()),
                "criteria": choice_criteria,
            },
            {
                "id": "quality_score",
                "type": "score",
                "prompt": f"Rate overall quality and completeness for: {clean_intent}",
                "scale": [0, 1, 2, 3, 4],
                "mad_confidence_min": float(mad_confidence_min),
            },
        ]
    else:
        base_questions = [dict(q) for q in questions]

    validated_base = list(validate_wire_questions(base_questions))
    assets = dict(state_assets or {})
    pack = JevQuestionPack(
        questions=validated_base,
        state_assets=assets,
        reverse_choices=reverse_choices,
    )
    wire_questions = list(pack.to_wire_questions())
    if not wire_questions and reverse_choices:
        wire_questions = list(
            build_debiased_choice_questions(validated_base, reverse_choices=reverse_choices)
        )

    if pilot_prevalence is not None and pilot_prevalence < 0.05:
        selected_codebook = (
            ecoc_codebook if ecoc_codebook in _ECOC_CODEBOOK_LINES else "PG(2,2)"
        )
        ecoc: dict[str, Any] = {
            "enabled": True,
            "codebook": selected_codebook,
            "num_lines": _ECOC_CODEBOOK_LINES[selected_codebook],
            "pilot_prevalence": float(pilot_prevalence),
        }
    else:
        ecoc = {
            "enabled": False,
            "codebook": None,
            "num_lines": 0,
            "pilot_prevalence": float(pilot_prevalence) if pilot_prevalence is not None else None,
        }

    packing_plan = _packing_plan_to_dict(
        plan_shared_state_packing(
            num_pools=max(1, int(num_pools)),
            questions_per_pool=max(1, len(wire_questions)),
            pool_tokens=max(0, int(pool_tokens)),
            ref_tokens=max(0, int(ref_tokens)),
            estimated_payload_bytes=max(0, int(estimated_payload_bytes)),
        )
    )

    _, provider_used, mode = _invoke_active_s2(
        prompt=f"Synthesize Jev S1 verification questions for intent: {clean_intent}",
        s2_handler=s2_handler,
        registry=registry,
        offline=offline,
        model=model,
    )

    return {
        "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
        "intent": clean_intent,
        "model_id": HOSTED_JEV_MODEL_ID,
        "questions": validated_base,
        "wire_questions": wire_questions,
        "reverse_choices": bool(reverse_choices),
        "mad_confidence_min": float(mad_confidence_min),
        "ecoc": ecoc,
        "packing_plan": packing_plan,
        "state_assets": assets,
        "mode": mode,
        "provider_used": provider_used,
    }


def compose_multimodal_s0_s1_s2_dag(
    intent: str,
    *,
    ui_snapshot: Mapping[str, Any] | str | None = None,
    media_attachments: Sequence[MultimodalMediaAttachment | Mapping[str, Any] | str | Path] | None = None,
    s2_handler: Callable[..., Any] | None = None,
    registry: S2ProviderRegistry | None = None,
    pilot_prevalence: float | None = None,
    plan_id: str | None = None,
    offline: bool = False,
    model: str | None = None,
    repo_root: str | Path | None = None,
    mad_confidence_min: float = 0.25,
    ecoc_codebook: str | None = None,
) -> dict[str, Any]:
    """Compose and validate a multimodal S0 -> S1 -> S2 ``smartscript.v2`` DAG.

    Fails closed on banned models or pre-dispatch policy violations
    (:class:`S2PolicyViolationError`), dynamically adapts to ``ACTIVE_NODE_KINDS``
    in :mod:`fractalpus.smartscripts.dag`, validates the lifted DAG, runs safety
    checks, checks CaMeL IFC taint/sink separation, and verifies mandatory
    ``deopt_policy`` declarations on UI/motor nodes.
    """
    if model is not None and is_model_banned_safe(model):
        raise ValueError(f"Model {model!r} is banned by policy")

    clean_intent = str(intent or "").strip()
    attachments = _coerce_media_attachments(media_attachments)
    req = MultimodalS2Request(
        prompt=clean_intent,
        attachments=attachments,
        model=model,
    )
    enforce_pre_dispatch_guards(
        req,
        provider_id="auto_composer",
        model=model,
        supported_modalities=frozenset({"text", "image", "audio", "video"}),
        cwd=repo_root,
    )

    from fractalpus.smartscripts.dag import (
        ACTIVE_NODE_KINDS,
        DagValidationError,
        lift_plan,
    )

    s2_kind = "multimodal_s2" if "multimodal_s2" in ACTIVE_NODE_KINDS else "embedded_s2"
    motor_kind = "ghost_hands_act" if "ghost_hands_act" in ACTIVE_NODE_KINDS else "det"

    jev_pack = synthesize_jev_question_pack(
        clean_intent,
        pilot_prevalence=pilot_prevalence,
        ecoc_codebook=ecoc_codebook,
        mad_confidence_min=mad_confidence_min,
        offline=True,
    )

    resolved_model = model or OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
    resolved_plan_id = plan_id or "multimodal-s0-s1-s2"
    serialized_attachments = [att.to_dict() for att in attachments]

    capture_spec: dict[str, Any] = {
        "action": "capture_ui_state",
        "command": "echo capture_ui_state",
        "description": f"Capture UI/environment state for: {clean_intent}",
        "effect_class": "read",
        "taint": "untrusted_external",
        "deopt_policy": {
            "on_selector_drift": "escalate_jev_s1",
            "fallback_tier": "jev_s1_then_s2",
            "max_retries": 2,
            "vision_escalate": True,
            "zero_regex_semantic_verdict": True,
        },
    }
    if ui_snapshot is not None:
        capture_spec["ui_snapshot"] = (
            dict(ui_snapshot) if isinstance(ui_snapshot, Mapping) else str(ui_snapshot)
        )

    s2_spec: dict[str, Any] = {
        "prompt_template": "Critique and heal the S0/S1 result for: {intent}",
        "prompt": f"Critique and heal the S0/S1 result for: {clean_intent}",
        "model": resolved_model,
        "output_schema": "json_object",
        "trigger": "on_artifact_ready",
    }
    if serialized_attachments:
        s2_spec["attachments"] = serialized_attachments

    manifest: dict[str, Any] = {
        "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
        "plan_id": resolved_plan_id,
        "id": resolved_plan_id,
        "name": resolved_plan_id,
        "description": clean_intent,
        "nodes": [
            {
                "id": "capture_ui_state",
                "kind": motor_kind,
                "depends_on": [],
                "spec": capture_spec,
            },
            {
                "id": "verify_jev_s1",
                "kind": "jev_s1",
                "depends_on": ["capture_ui_state"],
                "spec": {
                    "wire_type": "choice",
                    "trigger": "on_artifact_ready",
                    "model_id": HOSTED_JEV_MODEL_ID,
                    "prompt": f"Verify captured state for: {clean_intent}",
                    "questions": jev_pack["wire_questions"],
                    "pack_spec": jev_pack,
                    "sanitizes_taint": True,
                },
            },
            {
                "id": "critique_and_heal_s2",
                "kind": s2_kind,
                "depends_on": ["verify_jev_s1"],
                "spec": s2_spec,
            },
        ],
    }

    manifest["expr"] = build_plan_depot_expr(manifest)
    depot_validation = validate_manifest_via_ssdepot(manifest)
    calls_ssdepot = bool(depot_validation.get("calls_ssdepot", False))

    dag_valid = False
    try:
        lift_plan(manifest)
        dag_valid = True
    except DagValidationError:
        dag_valid = False

    from fractalpus.smartscripts.nl_creator import run_safety_checks

    safety_checks = run_safety_checks(manifest)
    ifc_violations = _check_camel_ifc(manifest)
    deopt_violations = _check_deopt_policies(manifest)

    _, provider_used, mode = _invoke_active_s2(
        prompt=f"Critique and heal multimodal DAG for intent: {clean_intent}",
        s2_handler=s2_handler,
        registry=registry,
        offline=offline,
        model=model,
        attachments=attachments,
        cwd=repo_root,
    )

    return {
        "manifest": manifest,
        "jev_pack": jev_pack,
        "calls_ssdepot": calls_ssdepot,
        "validation": {
            "dag_valid": dag_valid,
            "calls_ssdepot": calls_ssdepot,
            "ssdepot": depot_validation,
            "safety_checks": safety_checks,
            "ifc_ok": len(ifc_violations) == 0,
            "deopt_policy_ok": len(deopt_violations) == 0,
            "ifc_violations": ifc_violations,
            "deopt_violations": deopt_violations,
        },
        "provider_used": provider_used,
        "mode": mode,
        "attachments": serialized_attachments,
        "active_node_kinds_used": {
            "s2": s2_kind,
            "motor": motor_kind,
        },
    }


# ---------------------------------------------------------------------------
# WP-2 (#7282): 3-Gear (S0+S1+S2) SmartScript-First Gate & Sequence Crystallizer
# ---------------------------------------------------------------------------

_THREE_GEAR_SMARTSCRIPT_PATTERNS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("py-test", r"\bpytest\b", ("S0", "S1", "S2"), "fractalpus smartscript run py-test"),
    ("py-lint", r"\bruff\s+check\b", ("S0", "S1", "S2"), "fractalpus smartscript run py-lint"),
    ("blood-check", r"\bblood\s+check\b", ("S0", "S1", "S2"), "fractalpus smartscript run blood-check"),
    ("blood-test", r"\bblood\s+test\b", ("S0", "S1", "S2"), "fractalpus smartscript run blood-test"),
    ("pre-pr-verify", r"\bpre[_-]pr[_-]verify\b", ("S0", "S1", "S2"), "fractalpus smartscript run pre-pr-verify"),
    ("ci-unblock", r"\bgh\s+run\s+(?:view|list)\b", ("S0", "S1", "S2"), "fractalpus smartscript run ci-unblock"),
    ("merge-closeout", r"\bgh\s+pr\s+merge\b", ("S0", "S1", "S2"), "fractalpus smartscript run merge-closeout"),
    ("issue-and-link", r"\bgh\s+issue\s+create\b", ("S0", "S1", "S2"), "fractalpus smartscript run issue-and-link"),
    ("node-test", r"\bnpm\s+test\b|\bvitest\b", ("S0", "S1", "S2"), "fractalpus smartscript run node-test"),
)

_COMPILED_REDIRECT_PATTERNS: tuple[tuple[str, re.Pattern[str], tuple[str, ...], str], ...] = tuple(
    (sid, re.compile(pat, re.IGNORECASE), gears, inv)
    for sid, pat, gears, inv in _THREE_GEAR_SMARTSCRIPT_PATTERNS
)


def _normalize_command_step(cmd: str) -> str:
    """Normalize whitespace in a CLI command without executing it."""
    return " ".join(str(cmd).strip().split())


def detect_smartscript_redirect(
    commands: Sequence[str],
    *,
    min_occurrences: int = 2,
    known_scripts: Sequence[tuple[str, str, tuple[str, ...], str]] | None = None,
    depot_namespace: str = "fractalpus",
) -> list[dict[str, Any]]:
    """Detect repeated raw CLI commands matching existing 3-Gear SmartScripts.

    Returns a list of structured redirect dicts ready for inline
    ``[USE-SMARTSCRIPT]`` emission. Pure S0 inspection — never executes commands
    and never labels 3-Gear SmartScripts as ``"$0"``.
    """
    if min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences!r}")
    norm_cmds = [_normalize_command_step(c) for c in commands if str(c).strip()]
    if not norm_cmds:
        return []

    matchers = (
        tuple(
            (sid, re.compile(pat, re.IGNORECASE), tuple(gears), inv)
            for sid, pat, gears, inv in known_scripts
        )
        if known_scripts is not None
        else _COMPILED_REDIRECT_PATTERNS
    )

    redirects: list[dict[str, Any]] = []
    for sid, regex, gears, invocation in matchers:
        matched = [c for c in norm_cmds if regex.search(c)]
        if len(matched) < min_occurrences:
            continue
        gear_mix = "+".join(gears) if gears else "S0+S1+S2"
        depot_ref = f"depot://{depot_namespace}/{sid}@v1"
        message = (
            f"[USE-SMARTSCRIPT] Repeated raw command ({len(matched)}x) matches "
            f"3-Gear SmartScript '{sid}' [{gear_mix}: S0 deterministic + "
            f"S1 {HOSTED_JEV_MODEL_ID} + S2 {OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL}]. "
            f"Invoke: {invocation} ({depot_ref})"
        )
        redirects.append(
            {
                "smartscript_id": sid,
                "occurrences": len(matched),
                "matched_commands": matched,
                "gears": list(gears),
                "gear_mix": gear_mix,
                "s1_model": HOSTED_JEV_MODEL_ID,
                "s2_model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                "suggested_invocation": invocation,
                "depot_ref": depot_ref,
                "message": message,
            }
        )
    return redirects


def format_use_smartscript_redirect(redirect: Mapping[str, Any]) -> str:
    """Render an inline ``[USE-SMARTSCRIPT]`` redirect line from a redirect dict."""
    msg = redirect.get("message")
    if isinstance(msg, str) and msg.startswith("[USE-SMARTSCRIPT]"):
        return msg
    sid = str(redirect.get("smartscript_id") or "unknown")
    gear_mix = str(redirect.get("gear_mix") or "S0+S1+S2")
    invocation = str(redirect.get("suggested_invocation") or f"fractalpus smartscript run {sid}")
    occurrences = int(redirect.get("occurrences") or 1)
    depot_ref = str(redirect.get("depot_ref") or f"depot://fractalpus/{sid}@v1")
    return (
        f"[USE-SMARTSCRIPT] Repeated raw command ({occurrences}x) matches "
        f"3-Gear SmartScript '{sid}' [{gear_mix}]. Invoke: {invocation} ({depot_ref})"
    )


def detect_recurring_sequences(
    commands: Sequence[str],
    *,
    min_steps: int = 2,
    min_occurrences: int = 2,
) -> list[dict[str, Any]]:
    """Detect recurring contiguous 2+ step CLI sequences without executing them."""
    if min_steps < 2:
        raise ValueError(f"min_steps must be >= 2, got {min_steps!r}")
    if min_occurrences < 2:
        raise ValueError(f"min_occurrences must be >= 2, got {min_occurrences!r}")

    norm_cmds = [_normalize_command_step(c) for c in commands if str(c).strip()]
    if len(norm_cmds) < min_steps:
        return []

    counts: dict[tuple[str, ...], int] = {}
    max_len = min(len(norm_cmds), 6)
    for win_len in range(min_steps, max_len + 1):
        for i in range(len(norm_cmds) - win_len + 1):
            seq = tuple(norm_cmds[i : i + win_len])
            counts[seq] = counts.get(seq, 0) + 1

    recurring = [
        {"sequence": list(seq), "step_count": len(seq), "occurrences": count}
        for seq, count in counts.items()
        if count >= min_occurrences
    ]
    recurring.sort(key=lambda item: (-item["occurrences"], -item["step_count"], item["sequence"]))
    return recurring


def assert_three_gear_manifest(manifest: Mapping[str, Any]) -> None:
    """Anti-flattening guard: verify a SmartScript manifest contains S0, S1, and S2 gears."""
    if not isinstance(manifest, Mapping):
        raise TypeError("SmartScript manifest must be a mapping")
    gears = manifest.get("gears")
    if not isinstance(gears, Mapping):
        raise TypeError("Anti-flattening violation: manifest missing 'gears' mapping (S0+S1+S2 required)")
    missing_gears = [g for g in ("s0", "s1", "s2") if not isinstance(gears.get(g), Mapping)]
    if missing_gears:
        raise ValueError(
            f"Anti-flattening violation: manifest missing gear(s) {missing_gears}; "
            "SmartScripts must compose S0+S1+S2 (never S0-only macros)"
        )
    nodes = manifest.get("nodes")
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        raise TypeError("Anti-flattening violation: manifest missing 'nodes' sequence")
    kinds = {
        str(n.get("kind") or "").strip().lower()
        for n in nodes
        if isinstance(n, Mapping)
    }
    if "jev_s1" not in kinds:
        raise ValueError("Anti-flattening violation: manifest DAG missing S1 'jev_s1' node")
    if not ({"embedded_s2", "multimodal_s2"} & kinds):
        raise ValueError(
            "Anti-flattening violation: manifest DAG missing S2 'embedded_s2'/'multimodal_s2' node"
        )


def crystallize_sequence_to_three_gear(
    sequence: Sequence[str],
    *,
    smartscript_id: str | None = None,
    occurrences: int = 2,
    description: str = "",
    depot_namespace: str = "local",
) -> dict[str, Any]:
    """Compile a recurring 2+ step sequence into a TRUE 3-Gear (S0+S1+S2) SmartScript manifest.

    Enforces ARMOR anti-flattening: always emits explicit S0 (deterministic
    execution & receipts), S1 (hosted ``jev-1.16.0`` calibrated gating), and
    S2 (``deepseek-v4.1-flash-1214:floor`` diagnosis/healing/review) nodes and
    a ``depot://`` interoperability reference. Pure deterministic compilation —
    never executes the sequence steps.
    """
    steps = [_normalize_command_step(s) for s in sequence if str(s).strip()]
    if len(steps) < 2:
        raise ValueError("crystallize_sequence_to_three_gear requires at least 2 non-empty steps")

    digest = hashlib.sha256("\n".join(steps).encode("utf-8")).hexdigest()[:8]
    raw_slug = smartscript_id or f"seq-{digest}"
    slug = _validate_save_slug(raw_slug)
    depot_ref = f"depot://{depot_namespace}/{slug}@v1"

    nodes: list[dict[str, Any]] = []
    prev_id: str | None = None
    for idx, cmd in enumerate(steps):
        nid = f"s0_step_{idx}"
        nodes.append(
            {
                "id": nid,
                "kind": "det",
                "gear": "s0",
                "depends_on": [prev_id] if prev_id else [],
                "spec": {
                    "command": cmd,
                    "effect_class": "read_or_verify",
                    "description": f"S0 deterministic step {idx + 1}: {cmd}",
                },
            }
        )
        prev_id = nid

    s1_id = "s1_jev_gate"
    nodes.append(
        {
            "id": s1_id,
            "kind": "jev_s1",
            "gear": "s1",
            "depends_on": [prev_id] if prev_id else [],
            "spec": {
                "wire_type": "choice",
                "model_id": HOSTED_JEV_MODEL_ID,
                "prompt": f"Verify 3-Gear sequence '{slug}' outputs, detect anomalies, and route pass/heal/escalate.",
                "sanitizes_taint": True,
            },
        }
    )

    s2_id = "s2_diagnose_and_heal"
    nodes.append(
        {
            "id": s2_id,
            "kind": "embedded_s2",
            "gear": "s2",
            "depends_on": [s1_id],
            "spec": {
                "model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                "prompt_template": f"Diagnose any anomaly or failure in SmartScript '{slug}', propose minimal fix, and summarize receipts.",
                "output_schema": "json_object",
            },
        }
    )

    manifest: dict[str, Any] = {
        "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
        "plan_id": slug,
        "id": slug,
        "name": slug,
        "description": description or f"Crystallized 3-Gear SmartScript from {len(steps)}-step sequence ({occurrences}x observed)",
        "depot_ref": depot_ref,
        "occurrences": int(occurrences),
        "gears": {
            "s0": {
                "kind": "deterministic",
                "step_count": len(steps),
                "steps": list(steps),
            },
            "s1": {
                "kind": "jev_s1",
                "model_id": HOSTED_JEV_MODEL_ID,
                "wire_types": ["noul", "choice", "score"],
            },
            "s2": {
                "kind": "openrouter_floor",
                "model_id": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                "role": "diagnose_heal_synthesize",
            },
        },
        "nodes": nodes,
    }
    manifest["expr"] = build_plan_depot_expr(manifest)
    manifest["anti_flattening_verified"] = True
    assert_three_gear_manifest(manifest)
    return manifest

