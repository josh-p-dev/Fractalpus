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
import json
import os
import re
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
    ask_s1_pack,
    decide_tri_state,
)
from fractalpus.smartscripts.port_graph import (
    KNOWN_PORT_TYPES,
    PLAN_SCHEMA_VERSION,
    CompositionPlan,
    PackPortNode,
    find_composition_paths,
    load_port_catalog,
)

__all__ = [
    "AUTO_COMPOSER_SCHEMA_VERSION",
    "HOSTED_JEV_MODEL_ID",
    "OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL",
    "_validate_save_slug",
    "compose_goal",
    "crystallize_composition",
    "infer_goal_ports",
    "load_crystallized_composition",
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
        "cul",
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
    for pack in catalog:
        pack_text_parts = [
            pack.pack_id.replace("-", " ").replace("_", " "),
            pack.name.replace("-", " ").replace("_", " "),
            pack.category.replace("-", " ").replace("_", " "),
            pack.description,
            " ".join(pack.tags),
        ]
        pack_tokens = set(_tokenize(" ".join(pack_text_parts)))
        overlap = token_set & pack_tokens
        if not overlap:
            continue
        # Weight by fraction of goal tokens matched + raw overlap.
        relevance = len(overlap) * 1.1
        for prod in pack.produces:
            prod_tokens = set(
                _tokenize(
                    f"{prod.port.replace('_', ' ')} {prod.schema_type} {prod.description}"
                )
            )
            prod_overlap = len(token_set & prod_tokens)
            _bump(prod.schema_type, relevance + prod_overlap * 1.4)

    # 4. Select top scoring semantic goal outputs.
    ranked_outputs = sorted(
        ((score, p_type) for p_type, score in port_scores.items() if score >= 1.1),
        key=lambda item: (-item[0], item[1]),
    )
    goal_outputs: list[str] = [p_type for _, p_type in ranked_outputs]

    # If nothing crossed the strong threshold, fall back to the highest non-zero match.
    if not goal_outputs and port_scores:
        best_score, best_port = max((s, p) for p, s in port_scores.items())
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
        raise ValueError("save_as must be a string")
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


def _validate_manifest_dag(manifest: Mapping[str, Any]) -> None:
    """Validate ``smartscript.v2`` manifest schema and acyclicity via ``TopologicalSorter``."""
    if not isinstance(manifest, Mapping):
        raise ValueError("Composition manifest must be a mapping")
    schema_version = manifest.get("schema_version")
    if schema_version != PLAN_SCHEMA_VERSION:
        raise ValueError(
            f"Expected schema_version {PLAN_SCHEMA_VERSION!r}, got {schema_version!r}"
        )
    steps = manifest.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Composition manifest must contain a 'steps' list")

    step_ids: set[str] = set()
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise ValueError(f"steps[{idx}] must be a mapping")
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
            raise ValueError(f"step {sid!r} 'depends_on' must be a list")
        deps = [str(d).strip() for d in deps_raw if str(d).strip()]
        unknown = [d for d in deps if d not in step_ids]
        if unknown:
            raise ValueError(f"step {sid!r} depends on unknown step(s): {unknown}")
        sorter.add(sid, *deps)

    # Raises graphlib.CycleError if any cycle exists.
    list(sorter.static_order())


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
            for node in nodes:
                if isinstance(node, Mapping):
                    nid = str(node.get("node_id") or node.get("id") or node.get("pack_id") or "").strip()
                    if nid:
                        deps_by_node[nid] = []
            for edge in edges:
                if not isinstance(edge, Mapping):
                    continue
                src = str(edge.get("from_node") or "").strip()
                dst = str(edge.get("to_node") or "").strip()
                if src and src != "__input__" and dst in deps_by_node and src not in deps_by_node[dst]:
                    deps_by_node[dst].append(src)
            steps = []
            for node in nodes:
                if not isinstance(node, Mapping):
                    continue
                nid = str(node.get("node_id") or node.get("id") or node.get("pack_id") or "").strip()
                steps.append(
                    {
                        "id": nid,
                        "pack_id": str(node.get("pack_id") or nid),
                        "layer": int(node.get("layer", 0)),
                        "depends_on": deps_by_node.get(nid, []),
                        "consumes": list(node.get("consumes") or []),
                        "produces": list(node.get("produces") or []),
                        "inputs": dict(node.get("input_bindings") or node.get("inputs") or {}),
                        "cost_tier": str(node.get("cost_tier") or "s0_deterministic"),
                        "estimated_cost_usd": float(node.get("estimated_cost_usd", 0.0)),
                        "estimated_latency_ms": float(node.get("estimated_latency_ms", 25.0)),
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
                "edges": [dict(e) for e in edges if isinstance(e, Mapping)],
                "steps": steps,
                "estimates": {
                    "cost_usd": float(plan.get("estimated_cost_usd", 0.0)),
                    "latency_ms": float(plan.get("estimated_latency_ms", 0.0)),
                    "solve_ms": float(plan.get("solve_ms", 0.0)),
                },
            }
    else:
        raise ValueError("plan must be a CompositionPlan or mapping")

    _validate_manifest_dag(manifest)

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
        raise ValueError(f"Crystallized composition must be a JSON object: {target}")
    _validate_manifest_dag(data)
    return data


def _resolve_execute_composition_fn() -> Callable[..., Any] | None:
    """Lazily resolve ``composer_runtime.execute_composition`` if present."""
    for mod_name in ("fractalpus.smartscripts.composer_runtime",):
        try:
            mod = __import__(mod_name, fromlist=["execute_composition"])
            fn = getattr(mod, "execute_composition", None)
            if callable(fn):
                return fn
        except Exception:
            continue
    return None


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
        except Exception as exc:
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
    except Exception as exc:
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
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Optionally invoke OpenRouter ``:floor`` S2 planner when keyed and needed."""
    if not use_s2:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": "disabled_by_caller",
        }

    needs_s2 = (
        best_plan is None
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

    if not _has_openrouter_api_key():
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
            "available_packs": catalog_brief,
            "task": (
                "Suggest additional semantic goal_outputs (port type names) or "
                "ordered pack_ids to satisfy the goal. Respond with JSON object: "
                "{\"suggested_outputs\": [...], \"suggested_packs\": [...], \"notes\": \"...\"}."
            ),
        },
        ensure_ascii=False,
    )
    try:
        client = OpenRouterClient(
            fast_model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
            auto_provider_routing=True,
            fail_open=True,
            allow_registry_fallback=False,
        )
        res = client.ask_json(
            prompt,
            system="You are a concise SmartScript DAG planner. Return valid JSON only.",
            model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
            fast=True,
            temperature=0.0,
        )
    except Exception as exc:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": f"error_fallback:{type(exc).__name__}",
        }

    if not res.ok or not res.text:
        return None, {
            "s2_used": False,
            "s2_model": None,
            "s2_reason": f"error_fallback:{res.error or 'empty_response'}",
        }

    try:
        parsed = json.loads(res.text)
    except json.JSONDecodeError:
        parsed = {"raw_text": res.text}

    return parsed if isinstance(parsed, dict) else {"value": parsed}, {
        "s2_used": True,
        "s2_model": res.model or OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        "s2_reason": "ok",
        "s2_cache_hit": res.cache_hit,
        "s2_latency_ms": res.latency_ms,
        "s2_cost_usd": res.estimated_cost_usd,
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

    # Tier S2: optional OpenRouter :floor planning when unsatisfied or novel.
    s2_suggestion, s2_prov = _maybe_run_openrouter_s2(
        clean_goal,
        best_plan,
        active_catalog,
        inferred_goals=inferred_goals,
        use_s2=use_s2,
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

    provenance: dict[str, Any] = {
        "s0_used": True,
        "s0_latency_ms": s0_elapsed_ms,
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
        "plan": best_plan.to_dict() if best_plan is not None else None,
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
        except Exception as exc:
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
                    catalog=resolved_catalog,
                    pack_registry=pack_registry,
                    dry_run=dry_run,
                    repo_root=repo_root,
                )
            else:
                receipt = _run_plan_local(
                    best_plan,
                    pack_registry=pack_registry,
                    initial_inputs=initial_inputs,
                )
            if not isinstance(receipt, dict):
                to_dict = getattr(receipt, "to_dict", None)
                receipt = to_dict() if callable(to_dict) else {"result": receipt}
            result["executed"] = True
            result["execution_receipt"] = receipt
            if receipt.get("ok") is False:
                result["ok"] = False
                if "error" not in result:
                    result["error"] = "One or more composition steps failed during execution"
        except Exception as exc:
            result["ok"] = False
            result["executed"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"

    return result
