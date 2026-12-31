"""Pure-stdlib ``smartscript.v2`` Hybrid DAG IR.

Provides:
- Canonical DAG schema (``PLAN_SCHEMA_VERSION = "smartscript.v2"``) with
  deterministic round-trip serialization and SHA-256 canonical hashing.
- Cycle detection and topological ordering via ``graphlib.TopologicalSorter``.
- Nine active node kinds (``det``, ``jev_s1``, ``embedded_s2``, ``agentic_explore``,
  ``escalate_s2``, ``call``, ``seq``, ``parallel``, ``branch``) and two optional
  stub kinds (``map``, ``try_fallback``).
- Static safety invariants:
  - G9: fail-closed ban on clock/timer triggers for ``jev_s1`` nodes.
  - G8: deterministic safe-direction reducer (``revise > hold > escalate > proceed``)
    emitting ``deeperClass=True`` on contradiction.
  - Rev 28: OS-RAM-adaptive concurrency with ``None`` defaults (no static caps).
  - Rev 31 + G7: dynamic ``escalate_s2`` routing via ``scripts/gear_shifting.py``
    with deterministic size-before-cost ordinal fit views and zero hardcoded
    provider model identifiers.
- Auto-registered lift adapters for ``smartscript.v2`` and legacy step-list /
  manifest v1 dicts (non-mutating).
- CLI self-check: ``python -B -m fractalpus.smartscripts.dag --verify-ir-roundtrip``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import fnmatch
import graphlib
import hashlib
import importlib.util
import itertools
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from fractalpus.smartscripts import blood_motif_bridge
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

PLAN_SCHEMA_VERSION = "smartscript.v2"

ACTIVE_NODE_KINDS: frozenset[str] = frozenset(
    {
        "det",
        "jev_s1",
        "embedded_s2",
        "multimodal_s2",
        "agentic_explore",
        "escalate_s2",
        "ghost_hands_act",
        "call",
        "seq",
        "parallel",
        "branch",
    }
)
NODE_KIND_ALIASES: dict[str, str] = {
    "llm_s2": "embedded_s2",
    "motor_action": "ghost_hands_act",
}
OPTIONAL_NODE_KINDS: frozenset[str] = frozenset({"map", "try_fallback"})
ALL_NODE_KINDS: frozenset[str] = ACTIVE_NODE_KINDS | OPTIONAL_NODE_KINDS

ALLOWED_JEV_WIRE_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})
ALLOWED_EMBEDDED_S2_OUTPUT_MODES: frozenset[str] = frozenset({"text", "json_object"})
ALLOWED_EMBEDDED_S2_FALLBACK_KINDS: frozenset[str] = frozenset({"det", "escalate_s2", "hold"})
DEFAULT_EMBEDDED_S2_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"

ALLOWED_MULTIMODAL_S2_ROLES: frozenset[str] = frozenset(
    {"compile_dag", "synthesize_jev_pack", "temporal_critic", "heal_atlas"}
)
ALLOWED_GHOST_HANDS_CHANNELS: frozenset[str] = frozenset(
    {"native_api", "post_message", "uia", "send_input"}
)
ALLOWED_MODALITIES: frozenset[str] = frozenset({"text", "image", "audio", "video"})
ALLOWED_DEOPT_DRIFT_ACTIONS: frozenset[str] = frozenset(
    {"escalate_jev_s1", "escalate_multimodal_s2", "abort_fail_closed"}
)
DEFAULT_DEOPT_POLICY: dict[str, Any] = {
    "on_selector_drift": "abort_fail_closed",
    "fallback_vision": False,
    "emit_deopt_bailout": True,
}
_FORBIDDEN_DEOPT_POLICY_KEYS: frozenset[str] = frozenset(
    {"regex", "pattern", "regex_verdict", "re_match", "regexp", "match_regex"}
)
_FORBIDDEN_DEOPT_POLICY_VALUE_RE = re.compile(
    r"\b(regex|regex_verdict|re_match|regexp)\b", re.IGNORECASE
)
_FALLBACK_ATTACHMENT_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "secrets.json",
    "id_rsa",
    "credentials",
    "credentials.json",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "founder_horcrux",
    ".ssh/",
)
_FORBIDDEN_ATTACHMENT_SUBSTRINGS: tuple[str, ...] = (
    ".env",
    "id_rsa",
    "credentials",
    "secrets",
)

# G9 banned trigger tokens and gate keys for jev_s1 nodes.
_G9_BANNED_TRIGGER_TOKENS: frozenset[str] = frozenset(
    {
        "clock",
        "timer",
        "cron",
        "interval",
        "schedule",
        "scheduled",
        "sleep",
        "delay",
        "timeout_poll",
        "poll_timer",
        "wall_clock",
        "heartbeat",
        "periodic",
    }
)
_G9_BANNED_GATE_KEYS: frozenset[str] = frozenset(
    {
        "cron",
        "interval",
        "interval_s",
        "interval_ms",
        "schedule",
        "scheduled_at",
        "sleep_s",
        "delay_s",
        "timeout_poll",
        "timer",
        "timer_s",
        "clock_trigger",
        "wall_clock_trigger",
        "tick_s",
    }
)

# G8 safe-direction total precedence: revise > hold > escalate > proceed.
G8_VERDICT_PRECEDENCE: dict[str, int] = {
    "proceed": 0,
    "escalate": 1,
    "hold": 2,
    "revise": 3,
}
G8_VERDICT_ORDER: tuple[str, ...] = ("revise", "hold", "escalate", "proceed")

# Immutable sub-DAG ref pattern: <id>@<sha256-hex> (accepts sha256:<hex> or raw 64-hex).
_IMMUTABLE_REF_RE = re.compile(
    r"^[A-Za-z0-9._:/-]+@(?:sha256:)?[0-9a-fA-F]{64}$"
)

# Canonical hashing: reuse fractalpus.storage_io.sha256_canonical if available.
try:
    from fractalpus.storage_io import sha256_canonical as _storage_sha256_canonical
except Exception:  # pragma: no cover - standalone fallback
    _storage_sha256_canonical = None

try:
    from fractalpus.topology_ledger import (
        canonical_json_sha256 as _ledger_canonical_json_sha256,
    )
except Exception:  # pragma: no cover - standalone fallback
    _ledger_canonical_json_sha256 = None


class DagValidationError(ValueError):
    """Raised when a ``smartscript.v2`` DAG or node fails static validation."""


def canonical_json_dumps(value: Any) -> str:
    """Serialize ``value`` to deterministic canonical JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_hash(value: Any) -> str:
    """Compute a deterministic SHA-256 hex digest for ``value``."""
    if _storage_sha256_canonical is not None:
        return str(_storage_sha256_canonical(value))
    if _ledger_canonical_json_sha256 is not None:
        return str(_ledger_canonical_json_sha256(value))
    payload = canonical_json_dumps(value).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


try:
    from fractalpus.smartscripts.s2_providers.base import (
        resolve_forbidden_patterns_safe as _resolve_forbidden_patterns_safe,
    )
except Exception:  # pragma: no cover - standalone fallback
    _resolve_forbidden_patterns_safe = None


def _validate_attachment_path(raw_path: str, node_id: str) -> None:
    """Validate attachment path against Bucket-A privacy & traversal rules (GATE-08)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise DagValidationError(
            f"multimodal_s2 node '{node_id}': attachment path must be a non-empty string"
        )
    if "\x00" in raw_path:
        raise DagValidationError(
            f"multimodal_s2 node '{node_id}': attachment path contains null byte"
        )
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        raise DagValidationError(
            f"multimodal_s2 node '{node_id}': UNC attachment path rejected: {raw_path!r}"
        )
    norm_posix = raw_path.replace("\\", "/")
    segments = [seg for seg in norm_posix.split("/") if seg]
    if ".." in segments:
        raise DagValidationError(
            f"multimodal_s2 node '{node_id}': path traversal '..' rejected: {raw_path!r}"
        )

    lowered_posix = norm_posix.lower()
    basename = lowered_posix.rsplit("/", 1)[-1]

    for sub in _FORBIDDEN_ATTACHMENT_SUBSTRINGS:
        if sub in lowered_posix:
            raise DagValidationError(
                f"multimodal_s2 node '{node_id}': forbidden attachment path '{sub}' in {raw_path!r}"
            )

    patterns = (
        _resolve_forbidden_patterns_safe()
        if _resolve_forbidden_patterns_safe is not None
        else _FALLBACK_ATTACHMENT_FORBIDDEN_PATTERNS
    )
    for pattern in patterns:
        norm_pat = str(pattern).replace("\\", "/").lower()
        if not norm_pat:
            continue
        if any(ch in norm_pat for ch in ("*", "?", "[")):
            if fnmatch.fnmatch(lowered_posix, norm_pat) or fnmatch.fnmatch(basename, norm_pat):
                raise DagValidationError(
                    f"multimodal_s2 node '{node_id}': attachment path matches forbidden pattern "
                    f"{pattern!r}: {raw_path!r}"
                )
        elif norm_pat in lowered_posix:
            raise DagValidationError(
                f"multimodal_s2 node '{node_id}': attachment path matches forbidden pattern "
                f"{pattern!r}: {raw_path!r}"
            )


def _check_deopt_policy_recursive(node_id: str, obj: Any) -> None:
    """Recursively reject forbidden regex semantic verdict rules in ``deopt_policy``."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            norm_k = _normalize_token(str(k))
            if norm_k in _FORBIDDEN_DEOPT_POLICY_KEYS:
                raise DagValidationError(
                    f"ghost_hands_act node '{node_id}': forbidden regex key '{k}' in deopt_policy"
                )
            _check_deopt_policy_recursive(node_id, v)
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        for item in obj:
            _check_deopt_policy_recursive(node_id, item)
    elif isinstance(obj, str):
        if _FORBIDDEN_DEOPT_POLICY_VALUE_RE.search(obj):
            raise DagValidationError(
                f"ghost_hands_act node '{node_id}': forbidden regex rule value {obj!r} in deopt_policy"
            )


# ---------------------------------------------------------------------------
# G9: Static Clock/Timer Trigger Ban for jev_s1
# ---------------------------------------------------------------------------


def _normalize_token(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")


def _check_g9_no_timer_triggers(
    node_id: str,
    spec: Mapping[str, Any],
    *,
    node_kind: str = "jev_s1",
) -> None:
    """Fail closed if a ``jev_s1`` or ``embedded_s2`` node declares clock or timer triggers."""
    for key in spec.keys():
        norm_key = _normalize_token(str(key))
        if norm_key in _G9_BANNED_GATE_KEYS:
            raise DagValidationError(
                f"G9 violation on {node_kind} node '{node_id}': banned clock/timer key '{key}'"
            )

    trigger_val = spec.get("trigger")
    triggers_val = spec.get("triggers")
    candidates: list[Any] = []
    if trigger_val is not None:
        candidates.append(trigger_val)
    if isinstance(triggers_val, Sequence) and not isinstance(triggers_val, (str, bytes)):
        candidates.extend(triggers_val)
    elif triggers_val is not None:
        candidates.append(triggers_val)

    for item in candidates:
        if isinstance(item, str):
            norm = _normalize_token(item)
            if norm in _G9_BANNED_TRIGGER_TOKENS or any(
                tok == norm or f"{tok}_" in norm or f"_{tok}" in norm
                for tok in _G9_BANNED_TRIGGER_TOKENS
            ):
                raise DagValidationError(
                    f"G9 violation on {node_kind} node '{node_id}': banned clock/timer trigger '{item}'"
                )
        elif isinstance(item, Mapping):
            kind = item.get("kind") or item.get("type") or ""
            if isinstance(kind, str) and kind:
                _check_g9_no_timer_triggers(node_id, {"trigger": kind}, node_kind=node_kind)
            for k in item.keys():
                norm_k = _normalize_token(str(k))
                if norm_k in _G9_BANNED_GATE_KEYS:
                    raise DagValidationError(
                        f"G9 violation on {node_kind} node '{node_id}': banned clock/timer gate '{k}'"
                    )

    gate = spec.get("gate")
    if isinstance(gate, Mapping):
        _check_g9_no_timer_triggers(node_id, gate, node_kind=node_kind)


# ---------------------------------------------------------------------------
# G8: Deterministic Safe-Direction Reducer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class G8ReducerResult:
    """Result of applying the G8 safe-direction reducer."""

    verdict: str
    deeper_class: bool
    contradiction: bool
    inputs: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "deeperClass": self.deeper_class,
            "deeper_class": self.deeper_class,
            "contradiction": self.contradiction,
            "inputs": list(self.inputs),
            "precedence": list(G8_VERDICT_ORDER),
        }


def reduce_g8_verdicts(
    verdicts: Iterable[str],
    *,
    contradiction: bool = False,
) -> G8ReducerResult:
    """Reduce verdicts with exact precedence ``revise > hold > escalate > proceed``.

    Commutative, associative, and idempotent across all permutations. Any direct
    contradiction (two or more distinct verdicts present, or ``contradiction=True``)
    deterministically resolves to the safer verdict and sets ``deeperClass=True``.
    """
    normalized: list[str] = []
    for raw in verdicts:
        if not isinstance(raw, str):
            raise DagValidationError(f"G8 verdict must be a string, got {raw!r}")
        v = raw.strip().lower()
        if v not in G8_VERDICT_PRECEDENCE:
            raise DagValidationError(
                f"Unknown G8 verdict {raw!r}; expected one of {G8_VERDICT_ORDER}"
            )
        normalized.append(v)

    if not normalized:
        raise DagValidationError("G8 reducer requires at least one verdict")

    unique_sorted = tuple(
        sorted(set(normalized), key=lambda item: (-G8_VERDICT_PRECEDENCE[item], item))
    )
    winner = unique_sorted[0]
    has_contradiction = bool(contradiction) or (len(unique_sorted) > 1)
    return G8ReducerResult(
        verdict=winner,
        deeper_class=has_contradiction,
        contradiction=has_contradiction,
        inputs=unique_sorted,
    )


# ---------------------------------------------------------------------------
# Rev 28: OS-RAM-Adaptive Concurrency Resolution
# ---------------------------------------------------------------------------


def _default_headroom_probe() -> dict[str, Any]:
    """Call ``fractalpus.ghost_hands.orchestrator.compute_headroom_budget()``."""
    from fractalpus.ghost_hands.orchestrator import compute_headroom_budget

    return dict(compute_headroom_budget())


def resolve_adaptive_concurrency(
    requested: int | None = None,
    *,
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    min_workers: int = 1,
    bytes_per_worker: int = 256 * 1024 * 1024,
) -> dict[str, Any]:
    """Resolve effective concurrency without static hard caps (Rev 28).

    When ``requested`` is ``None``, probes live host headroom via
    ``fractalpus.ghost_hands.pool_scheduler.probe_live_host_headroom()`` and derives
    an advisory count from live CPU count and available RAM.
    """
    if min_workers < 1:
        raise DagValidationError(f"min_workers must be >= 1, got {min_workers!r}")
    if bytes_per_worker < 1:
        raise DagValidationError(f"bytes_per_worker must be >= 1, got {bytes_per_worker!r}")

    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise DagValidationError(
                f"requested concurrency must be a positive int or None, got {requested!r}"
            )
        return {
            "effective_concurrency": requested,
            "requested": requested,
            "adaptive": False,
            "source": "explicit",
        }

    probe_fn = headroom_probe or _default_headroom_probe
    try:
        headroom = dict(probe_fn())
    except Exception as exc:
        return {
            "effective_concurrency": min_workers,
            "requested": None,
            "adaptive": True,
            "source": "probe_unavailable",
            "degraded": True,
            "error": f"{type(exc).__name__}: {exc}",
        }

    cpu_count = headroom.get("cpu_count")
    ram_avail = headroom.get("ram_available_bytes")

    candidates: list[int] = []
    if isinstance(cpu_count, int) and cpu_count > 0:
        candidates.append(cpu_count)
    if isinstance(ram_avail, int) and ram_avail > 0:
        ram_workers = max(min_workers, ram_avail // bytes_per_worker)
        candidates.append(ram_workers)

    effective = max(min_workers, min(candidates)) if candidates else min_workers
    return {
        "effective_concurrency": int(effective),
        "requested": None,
        "adaptive": True,
        "source": "pool_scheduler.probe_live_host_headroom",
        "headroom": {
            "cpu_count": cpu_count,
            "ram_available_bytes": ram_avail,
            "ram_total_bytes": headroom.get("ram_total_bytes"),
        },
    }


# ---------------------------------------------------------------------------
# Rev 31 + G7: Dynamic escalate_s2 Routing (Size-Before-Cost Ordinal Fit Views)
# ---------------------------------------------------------------------------


def _find_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_embedded_s2_default_model(repo_root: Path | None = None) -> str:
    """Resolve default embedded S2 model from ``fractalpus.config.json`` when present."""
    root = repo_root if repo_root is not None else _find_repo_root()
    cfg_path = root / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                emb = data.get("embedded_llm")
                if isinstance(emb, Mapping):
                    model = emb.get("default_model")
                    if isinstance(model, str) and model.strip():
                        return model.strip()
        except (OSError, ValueError):
            pass
    return DEFAULT_EMBEDDED_S2_MODEL


def load_gear_shifting_module() -> tuple[Any | None, dict[str, Any]]:
    """Dynamically load ``scripts/gear_shifting.py`` without hardcoded model IDs."""
    mod = sys.modules.get("fractalpus_gear_shifting")
    if mod is not None:
        return mod, {"status": "ok", "source": "cache"}

    candidate = _find_repo_root() / "scripts" / "gear_shifting.py"
    if not candidate.is_file():
        return None, {
            "status": "degraded",
            "reason": f"gear_shifting_not_found:{candidate.name}",
        }

    try:
        spec = importlib.util.spec_from_file_location("fractalpus_gear_shifting", candidate)
        if spec is None or spec.loader is None:
            return None, {"status": "degraded", "reason": "spec_loader_unavailable"}
        loaded = importlib.util.module_from_spec(spec)
        sys.modules["fractalpus_gear_shifting"] = loaded
        spec.loader.exec_module(loaded)
        return loaded, {"status": "ok", "source": str(candidate.name)}
    except Exception as exc:
        sys.modules.pop("fractalpus_gear_shifting", None)
        return None, {
            "status": "degraded",
            "reason": f"gear_shifting_load_error:{type(exc).__name__}",
        }


def build_ordinal_fit_views(
    *,
    gear: str | None = None,
    tier: str = "peer_sniper",
) -> dict[str, Any]:
    """Return deterministic G7 ordinal fit views ordered size-before-cost.

    Loads candidate routes dynamically from ``scripts/gear_shifting.py``.
    If unavailable, returns a clean ``degraded`` receipt with empty candidates.
    """
    mod, receipt = load_gear_shifting_module()
    if mod is None:
        return {
            "status": "degraded",
            "ordering": "size_before_cost",
            "tier": tier,
            "gear": gear,
            "views": [],
            "receipt": receipt,
        }

    gear_order = tuple(getattr(mod, "GEAR_ORDER", ("eco", "cruise", "high", "overdrive")))
    default_gears = getattr(mod, "DEFAULT_GEARS", {})
    default_ranks = getattr(mod, "DEFAULT_GEAR_RANKS", {})

    selected_gears = (gear,) if (gear and gear in default_gears) else gear_order
    views: list[dict[str, Any]] = []
    for idx, gear_name in enumerate(selected_gears):
        cfg = default_gears.get(gear_name)
        if not isinstance(cfg, Mapping):
            continue
        models_map = cfg.get("models")
        if not isinstance(models_map, Mapping):
            continue
        tier_models = models_map.get(tier) or ()
        size_rank = int(default_ranks.get(gear_name, (idx + 1) * 10))
        cost_rank = idx
        views.append(
            {
                "gear": gear_name,
                "tier": tier,
                "size_rank": size_rank,
                "cost_rank": cost_rank,
                "ordinal_key": [size_rank, cost_rank],
                "candidate_count": len(tier_models),
                "candidates": list(tier_models),
            }
        )

    # G7: deterministic sort strictly size-before-cost.
    views.sort(key=lambda item: (item["size_rank"], item["cost_rank"], item["gear"]))
    return {
        "status": "ok",
        "ordering": "size_before_cost",
        "tier": tier,
        "gear": gear,
        "views": views,
        "receipt": receipt,
    }


def resolve_escalate_s2_route(
    *,
    gear: str | None = None,
    tier: str = "peer_sniper",
) -> dict[str, Any]:
    """Resolve an ``escalate_s2`` target dynamically via ``scripts/gear_shifting.py``."""
    fit = build_ordinal_fit_views(gear=gear, tier=tier)
    selected_candidate: str | None = None
    selected_gear: str | None = None
    for view in fit["views"]:
        if view["candidates"]:
            selected_candidate = str(view["candidates"][0])
            selected_gear = str(view["gear"])
            break
    return {
        "status": fit["status"],
        "ordering": "size_before_cost",
        "tier": tier,
        "selected_gear": selected_gear,
        "selected_candidate": selected_candidate,
        "ordinal_fit_views": fit["views"],
        "receipt": fit["receipt"],
    }


# ---------------------------------------------------------------------------
# DAG Node & Plan Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DagNode:
    """Validated node in a ``smartscript.v2`` Hybrid DAG."""

    id: str
    kind: str
    depends_on: tuple[str, ...] = ()
    spec: dict[str, Any] = field(default_factory=dict)
    optional_stub: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise DagValidationError(f"Node id must be a non-empty string, got {self.id!r}")
        normalized_kind = NODE_KIND_ALIASES.get(str(self.kind).strip().lower(), self.kind)
        object.__setattr__(self, "kind", normalized_kind)
        if self.kind not in ALL_NODE_KINDS:
            raise DagValidationError(
                f"Node '{self.id}': unsupported kind {self.kind!r}; "
                f"expected one of {sorted(ALL_NODE_KINDS)}"
            )
        if isinstance(self.depends_on, (str, bytes)) or not isinstance(self.depends_on, Iterable):
            raise DagValidationError(
                f"Node '{self.id}': depends_on must be a sequence of node ids, got {type(self.depends_on).__name__}"
            )
        normalized_deps = tuple(dict.fromkeys(self.depends_on))
        if self.id in normalized_deps:
            raise DagValidationError(
                f"DAG cycle detected: self-loop on node '{self.id}'"
            )
        object.__setattr__(self, "depends_on", normalized_deps)
        object.__setattr__(self, "optional_stub", self.kind in OPTIONAL_NODE_KINDS)
        spec_copy = copy.deepcopy(dict(self.spec))
        self._validate_spec(spec_copy)
        object.__setattr__(self, "spec", spec_copy)

    def _validate_spec(self, spec: dict[str, Any]) -> None:
        if self.kind == "det":
            spec.setdefault("effect_class", "pure")
            spec.setdefault("idempotent", True)
            if not any(spec.get(k) for k in ("callable", "command", "ref")):
                raise DagValidationError(
                    f"det node '{self.id}' requires one of 'callable', 'command', or 'ref'"
                )
        elif self.kind == "jev_s1":
            raw_pack = (
                spec.get("questions")
                if "questions" in spec and spec["questions"] is not None
                else spec.get("question_pack")
            )
            if raw_pack is not None:
                if (
                    isinstance(raw_pack, (str, bytes))
                    or not isinstance(raw_pack, Sequence)
                    or len(raw_pack) == 0
                ):
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': 'questions'/'question_pack' must be a non-empty sequence"
                    )
                node_wt = spec.get("wire_type")
                if "wire_type" in spec and node_wt is not None and node_wt not in ALLOWED_JEV_WIRE_TYPES:
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': invalid wire_type {node_wt!r}; "
                        f"allowed={sorted(ALLOWED_JEV_WIRE_TYPES)} ('json' is forbidden)"
                    )
                for idx, entry in enumerate(raw_pack):
                    if isinstance(entry, Mapping):
                        entry_wt = (
                            entry.get("wire_type") if "wire_type" in entry else entry.get("type")
                        )
                        if entry_wt not in ALLOWED_JEV_WIRE_TYPES:
                            raise DagValidationError(
                                f"jev_s1 node '{self.id}': packed question[{idx}] invalid wire_type "
                                f"{entry_wt!r}; allowed={sorted(ALLOWED_JEV_WIRE_TYPES)} ('json' is forbidden)"
                            )
                    elif isinstance(entry, str) and entry.strip():
                        if node_wt not in ALLOWED_JEV_WIRE_TYPES:
                            raise DagValidationError(
                                f"jev_s1 node '{self.id}': string question at index {idx} requires a valid "
                                f"node-level wire_type; got {node_wt!r}, allowed={sorted(ALLOWED_JEV_WIRE_TYPES)} "
                                "('json' is forbidden)"
                            )
                    else:
                        raise DagValidationError(
                            f"jev_s1 node '{self.id}': packed question at index {idx} must be a mapping "
                            "or non-empty string"
                        )
            else:
                wire_type = spec.get("wire_type")
                if wire_type not in ALLOWED_JEV_WIRE_TYPES:
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': invalid wire_type {wire_type!r}; "
                        f"allowed={sorted(ALLOWED_JEV_WIRE_TYPES)} ('json' is forbidden)"
                    )
            if "ecoc_config" in spec and spec["ecoc_config"] is not None:
                if not isinstance(spec["ecoc_config"], Mapping):
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': 'ecoc_config' must be a mapping"
                    )
            if "packing_mode" in spec and spec["packing_mode"] is not None:
                if not isinstance(spec["packing_mode"], str) or not spec["packing_mode"].strip():
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': 'packing_mode' must be a non-empty string"
                    )
            if "debias_choice" in spec and spec["debias_choice"] is not None:
                if not isinstance(spec["debias_choice"], bool):
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': 'debias_choice' must be a bool"
                    )
            if "mad_confidence_min" in spec and spec["mad_confidence_min"] is not None:
                mcm = spec["mad_confidence_min"]
                if (
                    isinstance(mcm, bool)
                    or not isinstance(mcm, (int, float))
                    or not (0.0 <= float(mcm) <= 1.0)
                ):
                    raise DagValidationError(
                        f"jev_s1 node '{self.id}': 'mad_confidence_min' must be a float in [0.0, 1.0]"
                    )
            _check_g9_no_timer_triggers(self.id, spec, node_kind="jev_s1")
        elif self.kind == "multimodal_s2":
            prompt_template = spec.get("prompt_template")
            prompt = spec.get("prompt")
            has_prompt = (
                (isinstance(prompt_template, str) and bool(prompt_template.strip()))
                or (isinstance(prompt, str) and bool(prompt.strip()))
            )
            if not has_prompt:
                raise DagValidationError(
                    f"multimodal_s2 node '{self.id}' requires a non-empty 'prompt' or 'prompt_template'"
                )
            for att_key in ("attachments", "media_paths"):
                if att_key in spec and spec[att_key] is not None:
                    items = spec[att_key]
                    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
                        raise DagValidationError(
                            f"multimodal_s2 node '{self.id}': '{att_key}' must be a sequence"
                        )
                    for idx, item in enumerate(items):
                        if isinstance(item, Path):
                            _validate_attachment_path(str(item), self.id)
                        elif isinstance(item, str):
                            _validate_attachment_path(item, self.id)
                        elif isinstance(item, Mapping):
                            p = item.get("path")
                            if not isinstance(p, str) or not p.strip():
                                raise DagValidationError(
                                    f"multimodal_s2 node '{self.id}': {att_key}[{idx}] requires non-empty 'path' string"
                                )
                            _validate_attachment_path(p, self.id)
                        else:
                            raise DagValidationError(
                                f"multimodal_s2 node '{self.id}': {att_key}[{idx}] must be str, Path, or mapping with 'path'"
                            )
            if "output_schema" in spec and spec["output_schema"] is not None:
                out_schema = spec["output_schema"]
                if isinstance(out_schema, str):
                    if out_schema not in ALLOWED_EMBEDDED_S2_OUTPUT_MODES:
                        raise DagValidationError(
                            f"multimodal_s2 node '{self.id}': invalid output_schema {out_schema!r}; "
                            f"expected one of {sorted(ALLOWED_EMBEDDED_S2_OUTPUT_MODES)} or a dict"
                        )
                elif not isinstance(out_schema, Mapping):
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': 'output_schema' must be 'text', 'json_object', or a dict"
                    )
            if "preferred_provider" in spec and spec["preferred_provider"] is not None:
                if (
                    not isinstance(spec["preferred_provider"], str)
                    or not spec["preferred_provider"].strip()
                ):
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': 'preferred_provider' must be a non-empty string"
                    )
            if "model" in spec and spec["model"] is not None:
                if not isinstance(spec["model"], str) or not spec["model"].strip():
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': 'model' must be a non-empty string"
                    )
            if "require_modalities" in spec and spec["require_modalities"] is not None:
                mods = spec["require_modalities"]
                if isinstance(mods, (str, bytes)) or not isinstance(mods, Sequence):
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': 'require_modalities' must be a sequence of strings"
                    )
                for m in mods:
                    if not isinstance(m, str) or m not in ALLOWED_MODALITIES:
                        raise DagValidationError(
                            f"multimodal_s2 node '{self.id}': invalid modality {m!r}; "
                            f"allowed={sorted(ALLOWED_MODALITIES)}"
                        )
            if "s2_role" in spec and spec["s2_role"] is not None:
                role = spec["s2_role"]
                if not isinstance(role, str) or role not in ALLOWED_MULTIMODAL_S2_ROLES:
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': invalid s2_role {role!r}; "
                        f"allowed={sorted(ALLOWED_MULTIMODAL_S2_ROLES)}"
                    )
            if "timeout_s" in spec and spec["timeout_s"] is not None:
                ts = spec["timeout_s"]
                if isinstance(ts, bool) or not isinstance(ts, (int, float)) or float(ts) <= 0.0:
                    raise DagValidationError(
                        f"multimodal_s2 node '{self.id}': 'timeout_s' must be a positive number"
                    )
            _check_g9_no_timer_triggers(self.id, spec, node_kind="multimodal_s2")
        elif self.kind == "ghost_hands_act":
            action = spec.get("action")
            if not isinstance(action, str) or not action.strip():
                raise DagValidationError(
                    f"ghost_hands_act node '{self.id}' requires a non-empty 'action' string"
                )
            if "deopt_policy" not in spec or spec["deopt_policy"] is None:
                spec["deopt_policy"] = copy.deepcopy(DEFAULT_DEOPT_POLICY)
            deopt_policy = spec["deopt_policy"]
            if not isinstance(deopt_policy, Mapping) or len(deopt_policy) == 0:
                raise DagValidationError(
                    f"ghost_hands_act node '{self.id}': 'deopt_policy' must be a non-empty mapping"
                )
            _check_deopt_policy_recursive(self.id, deopt_policy)
            if "on_selector_drift" in deopt_policy:
                drift = deopt_policy["on_selector_drift"]
                if not isinstance(drift, str) or drift not in ALLOWED_DEOPT_DRIFT_ACTIONS:
                    raise DagValidationError(
                        f"ghost_hands_act node '{self.id}': invalid on_selector_drift {drift!r}; "
                        f"allowed={sorted(ALLOWED_DEOPT_DRIFT_ACTIONS)}"
                    )
            if "fallback_vision" in deopt_policy and not isinstance(
                deopt_policy["fallback_vision"], bool
            ):
                raise DagValidationError(
                    f"ghost_hands_act node '{self.id}': deopt_policy['fallback_vision'] must be a bool"
                )
            if "emit_deopt_bailout" in deopt_policy and not isinstance(
                deopt_policy["emit_deopt_bailout"], bool
            ):
                raise DagValidationError(
                    f"ghost_hands_act node '{self.id}': deopt_policy['emit_deopt_bailout'] must be a bool"
                )
            if "channel" in spec and spec["channel"] is not None:
                ch = spec["channel"]
                if not isinstance(ch, str) or ch not in ALLOWED_GHOST_HANDS_CHANNELS:
                    raise DagValidationError(
                        f"ghost_hands_act node '{self.id}': invalid channel {ch!r}; "
                        f"allowed={sorted(ALLOWED_GHOST_HANDS_CHANNELS)}"
                    )
        elif self.kind == "embedded_s2":
            prompt_template = spec.get("prompt_template")
            prompt = spec.get("prompt")
            has_prompt = (
                (isinstance(prompt_template, str) and bool(prompt_template.strip()))
                or (isinstance(prompt, str) and bool(prompt.strip()))
            )
            if not has_prompt:
                raise DagValidationError(
                    f"embedded_s2 node '{self.id}' requires a non-empty 'prompt_template' or 'prompt'"
                )
            if "model" not in spec or spec["model"] is None:
                spec["model"] = resolve_embedded_s2_default_model()
            elif not isinstance(spec["model"], str) or not spec["model"].strip():
                raise DagValidationError(
                    f"embedded_s2 node '{self.id}': 'model' must be a non-empty string"
                )
            if "system_prompt" in spec and spec["system_prompt"] is not None:
                if not isinstance(spec["system_prompt"], str):
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': 'system_prompt' must be a string"
                    )
            if "input_bindings" in spec and spec["input_bindings"] is not None:
                if not isinstance(spec["input_bindings"], Mapping):
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': 'input_bindings' must be a mapping"
                    )
            if "output_schema" in spec and spec["output_schema"] is not None:
                out_schema = spec["output_schema"]
                if isinstance(out_schema, str):
                    if out_schema not in ALLOWED_EMBEDDED_S2_OUTPUT_MODES:
                        raise DagValidationError(
                            f"embedded_s2 node '{self.id}': invalid output_schema {out_schema!r}; "
                            f"expected one of {sorted(ALLOWED_EMBEDDED_S2_OUTPUT_MODES)} or a dict"
                        )
                elif not isinstance(out_schema, Mapping):
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': 'output_schema' must be 'text', 'json_object', or a dict"
                    )
            else:
                spec.setdefault("output_schema", "text")
            if "max_tokens" in spec and spec["max_tokens"] is not None:
                mt = spec["max_tokens"]
                if isinstance(mt, bool) or not isinstance(mt, int) or mt < 1:
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': 'max_tokens' must be a positive int"
                    )
            if "temperature" in spec and spec["temperature"] is not None:
                temp = spec["temperature"]
                if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not (0.0 <= float(temp) <= 2.0):
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': 'temperature' must be a float in [0.0, 2.0]"
                    )
            if "verify_with_jev_s1" in spec and not isinstance(spec["verify_with_jev_s1"], bool):
                raise DagValidationError(
                    f"embedded_s2 node '{self.id}': 'verify_with_jev_s1' must be a bool"
                )
            if "fallback_kind" in spec and spec["fallback_kind"] is not None:
                fk = spec["fallback_kind"]
                if not isinstance(fk, str) or fk not in ALLOWED_EMBEDDED_S2_FALLBACK_KINDS:
                    raise DagValidationError(
                        f"embedded_s2 node '{self.id}': invalid fallback_kind {fk!r}; "
                        f"allowed={sorted(ALLOWED_EMBEDDED_S2_FALLBACK_KINDS)}"
                    )
            _check_g9_no_timer_triggers(self.id, spec, node_kind="embedded_s2")
        elif self.kind == "agentic_explore":
            goal = spec.get("goal")
            prompt = spec.get("prompt")
            has_goal = (
                (isinstance(goal, str) and bool(goal.strip()))
                or (isinstance(prompt, str) and bool(prompt.strip()))
            )
            if not has_goal:
                raise DagValidationError(
                    f"agentic_explore node '{self.id}' requires a non-empty 'goal' or 'prompt'"
                )
            if "initial_files" in spec and spec["initial_files"] is not None:
                init_files = spec["initial_files"]
                if (
                    isinstance(init_files, (str, bytes))
                    or not isinstance(init_files, Sequence)
                    or not all(isinstance(p, str) for p in init_files)
                ):
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'initial_files' must be a sequence of strings"
                    )
            if "toolset" in spec and spec["toolset"] is not None:
                toolset = spec["toolset"]
                valid_toolset = (
                    isinstance(toolset, (str, Mapping))
                    or (isinstance(toolset, Sequence) and not isinstance(toolset, bytes))
                    or callable(toolset)
                )
                if not valid_toolset:
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'toolset' must be a str, mapping, sequence, or callable"
                    )
            for flag in ("jev_pre_gate", "jev_final_check"):
                if flag in spec and spec[flag] is not None and not isinstance(spec[flag], bool):
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': '{flag}' must be a bool"
                    )
            if "output_schema" in spec and spec["output_schema"] is not None:
                out_schema = spec["output_schema"]
                if isinstance(out_schema, str):
                    if out_schema not in ALLOWED_EMBEDDED_S2_OUTPUT_MODES:
                        raise DagValidationError(
                            f"agentic_explore node '{self.id}': invalid output_schema {out_schema!r}; "
                            f"expected one of {sorted(ALLOWED_EMBEDDED_S2_OUTPUT_MODES)} or a dict"
                        )
                elif not isinstance(out_schema, Mapping):
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'output_schema' must be 'text', 'json_object', or a dict"
                    )
            if "system_prompt" in spec and spec["system_prompt"] is not None:
                if not isinstance(spec["system_prompt"], str):
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'system_prompt' must be a string"
                    )
            if "model" in spec and spec["model"] is not None:
                if not isinstance(spec["model"], str) or not spec["model"].strip():
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'model' must be a non-empty string"
                    )
            if "max_tokens" in spec and spec["max_tokens"] is not None:
                mt = spec["max_tokens"]
                if isinstance(mt, bool) or not isinstance(mt, int) or mt < 1:
                    raise DagValidationError(
                        f"agentic_explore node '{self.id}': 'max_tokens' must be a positive int"
                    )
            _check_g9_no_timer_triggers(self.id, spec, node_kind="agentic_explore")
        elif self.kind == "escalate_s2":
            spec.setdefault("tier", "peer_sniper")
            spec.setdefault("ordering", "size_before_cost")
        elif self.kind == "call":
            ref = spec.get("ref")
            if not isinstance(ref, str) or not _IMMUTABLE_REF_RE.match(ref):
                raise DagValidationError(
                    f"call node '{self.id}' requires immutable '<id>@sha256' ref, got {ref!r}"
                )
        elif self.kind == "seq":
            children = spec.get("children", [])
            if not isinstance(children, list):
                raise DagValidationError(f"seq node '{self.id}': 'children' must be a list")
        elif self.kind == "parallel":
            spec.setdefault("max_concurrency", None)
            mc = spec["max_concurrency"]
            if mc is not None and (isinstance(mc, bool) or not isinstance(mc, int) or mc < 1):
                raise DagValidationError(
                    f"parallel node '{self.id}': max_concurrency must be positive int or None"
                )
        elif self.kind == "branch":
            routes = spec.get("routes", {})
            if not isinstance(routes, Mapping):
                raise DagValidationError(f"branch node '{self.id}': 'routes' must be a mapping")
        elif self.kind == "map":
            spec.setdefault("max_items", None)
            spec.setdefault("max_concurrency", None)
            for field_name in ("max_items", "max_concurrency"):
                val = spec[field_name]
                if val is not None and (
                    isinstance(val, bool) or not isinstance(val, int) or val < 1
                ):
                    raise DagValidationError(
                        f"map node '{self.id}': {field_name} must be positive int or None"
                    )
        elif self.kind == "try_fallback":
            has_committed = bool(spec.get("has_committed", False))
            post_commit_deopt = bool(spec.get("post_commit_deopt", False))
            spec["has_committed"] = has_committed
            spec["post_commit_deopt"] = post_commit_deopt
            if has_committed and not post_commit_deopt:
                action = str(spec.get("on_error", "")).strip().lower()
                if action in {"rollback", "retry", "blind_retry"}:
                    raise DagValidationError(
                        f"try_fallback node '{self.id}': refusing blind {action} after commit "
                        f"without post_commit_deopt=True"
                    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "depends_on": list(self.depends_on),
            "optional_stub": self.optional_stub,
            "spec": copy.deepcopy(self.spec),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DagNode:
        if not isinstance(data, Mapping):
            raise DagValidationError(
                f"DagNode.from_dict expects a mapping, got {type(data).__name__}"
            )
        if "id" not in data or "kind" not in data:
            raise DagValidationError("DagNode.from_dict requires both 'id' and 'kind' fields")
        raw_deps = data.get("depends_on", ())
        if isinstance(raw_deps, (str, bytes)) or not isinstance(raw_deps, Sequence):
            raise DagValidationError(
                f"Node '{data.get('id')}': 'depends_on' must be a sequence of strings"
            )
        raw_spec = data.get("spec", {})
        if not isinstance(raw_spec, Mapping):
            raise DagValidationError(
                f"Node '{data.get('id')}': 'spec' must be a mapping"
            )
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            depends_on=tuple(str(d) for d in raw_deps),
            spec=dict(raw_spec),
            optional_stub=bool(data.get("optional_stub", False)),
        )


@dataclass(frozen=True)
class DagPlan:
    """Compiled, topologically sorted ``smartscript.v2`` Hybrid DAG."""

    plan_id: str
    nodes: tuple[DagNode, ...]
    topo_order: tuple[str, ...]
    schema_version: str = PLAN_SCHEMA_VERSION
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "metadata": copy.deepcopy(self.metadata),
            "nodes": [n.to_dict() for n in self.nodes],
            "topo_order": list(self.topo_order),
        }

    def canonical_hash(self) -> str:
        return canonical_hash(self.to_dict())

    def to_json(self) -> str:
        return canonical_json_dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DagPlan:
        if not isinstance(data, Mapping):
            raise DagValidationError(
                f"DagPlan.from_dict expects a mapping, got {type(data).__name__}"
            )
        if "extends" in data or "mixins" in data:
            data = _maybe_resolve_inheritance(data)
        version = data.get("schema_version")
        if version != PLAN_SCHEMA_VERSION:
            raise DagValidationError(
                f"Expected schema_version {PLAN_SCHEMA_VERSION!r}, got {version!r}"
            )
        if "plan_id" not in data:
            raise DagValidationError("DagPlan.from_dict requires 'plan_id'")
        raw_nodes = data.get("nodes", ())
        if isinstance(raw_nodes, (str, bytes)) or not isinstance(raw_nodes, Sequence):
            raise DagValidationError("DagPlan.from_dict requires 'nodes' to be a sequence")
        nodes = [DagNode.from_dict(item) for item in raw_nodes]
        return compile_dag(
            plan_id=str(data["plan_id"]),
            nodes=nodes,
            metadata=dict(data.get("metadata", {})),
        )


def compile_dag(
    plan_id: str,
    nodes: Sequence[DagNode | Mapping[str, Any]],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> DagPlan:
    """Validate nodes, detect cycles with ``graphlib.TopologicalSorter``, and build a ``DagPlan``."""
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise DagValidationError(f"plan_id must be a non-empty string, got {plan_id!r}")
    if isinstance(nodes, (str, bytes)) or not isinstance(nodes, Sequence):
        raise DagValidationError(
            f"nodes must be a sequence of DagNode or mappings, got {type(nodes).__name__}"
        )

    node_list: list[DagNode] = []
    by_id: dict[str, DagNode] = {}
    for item in nodes:
        node = item if isinstance(item, DagNode) else DagNode.from_dict(item)
        if node.id in by_id:
            raise DagValidationError(f"Duplicate node id '{node.id}'")
        by_id[node.id] = node
        node_list.append(node)

    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for node in node_list:
        for dep in node.depends_on:
            if dep not in by_id:
                raise DagValidationError(
                    f"Node '{node.id}' depends on unknown node '{dep}'"
                )
        sorter.add(node.id, *node.depends_on)

    try:
        topo_order = tuple(sorter.static_order())
    except graphlib.CycleError as exc:
        raise DagValidationError(f"DAG cycle detected: {exc}") from exc

    sorted_nodes = tuple(by_id[nid] for nid in topo_order)
    return DagPlan(
        plan_id=plan_id,
        nodes=sorted_nodes,
        topo_order=topo_order,
        schema_version=PLAN_SCHEMA_VERSION,
        metadata=copy.deepcopy(dict(metadata or {})),
    )


# ---------------------------------------------------------------------------
# Lift Adapter Registry (smartscript.v2 + legacy v1 step-list / manifest)
# ---------------------------------------------------------------------------

LiftAdapter = Callable[[Mapping[str, Any]], DagPlan]
_LIFT_ADAPTERS: dict[str, LiftAdapter] = {}


def register_lift_adapter(schema_version: str, adapter: LiftAdapter) -> None:
    """Register a lift adapter for ``schema_version``."""
    if not schema_version or not isinstance(schema_version, str):
        raise DagValidationError("schema_version must be a non-empty string")
    _LIFT_ADAPTERS[schema_version] = adapter


def get_lift_adapter(schema_version: str) -> LiftAdapter:
    """Look up a registered lift adapter by ``schema_version``."""
    if schema_version not in _LIFT_ADAPTERS:
        raise DagValidationError(
            f"No lift adapter registered for schema_version {schema_version!r}"
        )
    return _LIFT_ADAPTERS[schema_version]


def list_lift_adapters() -> tuple[str, ...]:
    """Return all registered lift adapter schema version keys."""
    return tuple(sorted(_LIFT_ADAPTERS.keys()))


def _maybe_resolve_inheritance(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Lazily resolve ``extends``/``mixins`` inheritance only when present."""
    if "extends" not in raw and "mixins" not in raw:
        return dict(raw)
    from fractalpus.smartscripts.mixins import resolve_smartscript_inheritance

    return dict(
        resolve_smartscript_inheritance(
            raw,
            search_dirs=raw.get("search_dirs"),
            registry=raw.get("registry"),
        )
    )


def lift_plan(raw: Mapping[str, Any]) -> DagPlan:
    """Lift a raw plan dict into ``smartscript.v2`` without mutating ``raw``."""
    snapshot = _maybe_resolve_inheritance(copy.deepcopy(dict(raw)))
    version = str(
        snapshot.get("schema_version")
        or ("step_list" if "steps" in snapshot else PLAN_SCHEMA_VERSION)
    )
    return get_lift_adapter(version)(snapshot)


def _lift_v2(raw: Mapping[str, Any]) -> DagPlan:
    return DagPlan.from_dict(raw)


def _lift_legacy_v1(raw: Mapping[str, Any]) -> DagPlan:
    """Lift legacy step-list / manifest v1 dicts into ``smartscript.v2``."""
    plan_id = str(raw.get("plan_id") or raw.get("id") or "legacy-plan")
    steps = raw.get("steps") or []
    nodes: list[DagNode] = []
    prev_id: str | None = None

    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise DagValidationError(f"Legacy step at index {idx} must be a mapping")
        step_id = str(step.get("id") or f"step_{idx}")
        raw_kind = str(step.get("kind") or step.get("type") or "det").lower()
        deps: tuple[str, ...] = (prev_id,) if prev_id is not None else ()

        if raw_kind in {"det", "command", "tool", "shell"}:
            kind = "det"
            spec = {"ref": str(step.get("ref") or step.get("command") or step_id)}
        elif raw_kind in {"jev", "jev_s1", "judge", "s1"}:
            kind = "jev_s1"
            spec = {"wire_type": str(step.get("wire_type") or "choice")}
            if "trigger" in step:
                spec["trigger"] = step["trigger"]
        elif raw_kind in {"escalate", "escalate_s2", "s2"}:
            kind = "escalate_s2"
            spec = {"tier": str(step.get("tier") or "peer_sniper")}
        elif raw_kind == "multimodal_s2":
            kind = "multimodal_s2"
            spec = dict(step.get("spec") or {})
            if "prompt" not in spec and "prompt_template" not in spec:
                if "prompt" in step:
                    spec["prompt"] = step["prompt"]
                elif "prompt_template" in step:
                    spec["prompt_template"] = step["prompt_template"]
        elif raw_kind in {"ghost_hands_act", "motor_action"}:
            kind = "ghost_hands_act"
            spec = dict(step.get("spec") or {})
            if "action" not in spec and "action" in step:
                spec["action"] = step["action"]
        elif raw_kind == "seq":
            kind = "seq"
            spec = {"children": list(step.get("children", []))}
        else:
            kind = "det"
            spec = {"ref": str(step.get("ref") or step_id), "legacy_kind": raw_kind}

        nodes.append(DagNode(id=step_id, kind=kind, depends_on=deps, spec=spec))
        prev_id = step_id

    return compile_dag(
        plan_id=plan_id,
        nodes=nodes,
        metadata={"lifted_from": str(raw.get("schema_version") or "legacy.v1")},
    )


# Auto-register adapters on import.
register_lift_adapter(PLAN_SCHEMA_VERSION, _lift_v2)
register_lift_adapter("smartscript.v1", _lift_legacy_v1)
register_lift_adapter("manifest.v1", _lift_legacy_v1)
register_lift_adapter("step_list", _lift_legacy_v1)


# ---------------------------------------------------------------------------
# Blood S0 DAG Scheduler, Dependency-Hash Cache & Trajectory Crystallizer
# ---------------------------------------------------------------------------

_FNV1A_64_OFFSET = 0xCBF29CE484222325
_FNV1A_64_PRIME = 0x100000001B3
_FNV1A_64_MASK = (1 << 64) - 1
_NATIVE_VALIDATION_CODES: frozenset[str] = frozenset(
    {
        "CYCLE_DETECTED",
        "MISSING_DEPENDENCY",
        "DUPLICATE_STEP_ID",
        "EMPTY_STEP_ID",
    }
)
_DEP_HASH_CACHE: dict[tuple[str, bool], dict[str, Any]] = {}


def _fnv1a_64_hex(text: str) -> str:
    h = _FNV1A_64_OFFSET
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * _FNV1A_64_PRIME) & _FNV1A_64_MASK
    return f"{h:016x}"


def _schedule_dag_python(
    plan_id: str,
    node_list: list[DagNode],
) -> dict[str, Any]:
    by_id: dict[str, DagNode] = {}
    for node in node_list:
        if node.id in by_id:
            raise DagValidationError(f"Duplicate node id '{node.id}'")
        by_id[node.id] = node

    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for node in node_list:
        for dep in node.depends_on:
            if dep not in by_id:
                raise DagValidationError(
                    f"Node '{node.id}' depends on unknown node '{dep}'"
                )
        sorter.add(node.id, *node.depends_on)

    try:
        topo_order = list(sorter.static_order())
    except graphlib.CycleError as exc:
        raise DagValidationError(f"DAG cycle detected: {exc}") from exc

    levels: dict[str, int] = {}
    for nid in topo_order:
        deps = by_id[nid].depends_on
        levels[nid] = 0 if not deps else (1 + max(levels[d] for d in deps))

    max_level = max(levels.values(), default=-1)
    waves: list[list[str]] = [[] for _ in range(max_level + 1)]
    for nid in topo_order:
        waves[levels[nid]].append(nid)

    node_dep_hashes: dict[str, str] = {}
    for nid in topo_order:
        node = by_id[nid]
        dep_parts = ",".join(f"{d}:{node_dep_hashes[d]}" for d in sorted(node.depends_on))
        payload = f"{node.id}|{node.kind}|{canonical_json_dumps(node.spec)}|{dep_parts}"
        node_dep_hashes[nid] = _fnv1a_64_hex(payload)

    plan_parts = ",".join(f"{nid}:{node_dep_hashes[nid]}" for nid in topo_order)
    plan_dep_hash = _fnv1a_64_hex(f"{plan_id}|{plan_parts}")

    return {
        "topo_order": topo_order,
        "waves": waves,
        "node_dep_hashes": node_dep_hashes,
        "plan_dep_hash": plan_dep_hash,
    }


def _invoke_native_dag_topo(
    bin_path: Path,
    plan_id: str,
    node_list: list[DagNode],
    *,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None]:
    payload_in = json.dumps(
        {
            "plan_id": plan_id,
            "nodes": [
                {
                    "id": n.id,
                    "kind": n.kind,
                    "depends_on": list(n.depends_on),
                    "spec_json": canonical_json_dumps(n.spec),
                }
                for n in node_list
            ],
        },
        separators=(",", ":"),
        ensure_ascii=True,
    )
    try:
        proc = subprocess.run(
            [str(bin_path), "topo"],
            input=payload_in,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout:{timeout_s}s"
    except OSError as exc:
        return None, f"exec_error:{exc}"

    stdout_text = (proc.stdout or "").strip()
    parsed: dict[str, Any] | None = None
    if stdout_text:
        try:
            raw = json.loads(stdout_text)
            if isinstance(raw, dict):
                parsed = raw
        except json.JSONDecodeError:
            parsed = None

    if parsed is not None and parsed.get("ok") is False:
        err_code = str(
            parsed.get("error_code") or parsed.get("code") or parsed.get("error") or ""
        ).strip()
        if err_code in _NATIVE_VALIDATION_CODES or any(
            code in err_code for code in _NATIVE_VALIDATION_CODES
        ):
            detail = parsed.get("message") or parsed.get("detail") or err_code
            raise DagValidationError(f"Blood S0 DAG validation failed ({err_code}): {detail}")
        return None, f"native_error:{err_code or 'unknown'}"

    if proc.returncode != 0:
        stderr_text = (proc.stderr or "").strip()
        for code in _NATIVE_VALIDATION_CODES:
            if code in stderr_text or code in stdout_text:
                raise DagValidationError(
                    f"Blood S0 DAG validation failed ({code}): {stderr_text or stdout_text}"
                )
        first_line = stderr_text.splitlines()[0][:160] if stderr_text else f"exit_code:{proc.returncode}"
        return None, f"nonzero_exit:{proc.returncode}:{first_line}"

    if parsed is None:
        return None, "invalid_or_empty_json"

    topo_order = parsed.get("topo_order")
    waves = parsed.get("waves")
    raw_node_dep_hashes = parsed.get("node_dep_hashes")
    plan_dep_hash = parsed.get("plan_dep_hash")
    if isinstance(raw_node_dep_hashes, dict):
        node_dep_hashes = {str(k): str(v) for k, v in raw_node_dep_hashes.items()}
    elif isinstance(raw_node_dep_hashes, list):
        node_dep_hashes = {}
        for item in raw_node_dep_hashes:
            if isinstance(item, Mapping) and "id" in item:
                h_val = item.get("dep_hash") if "dep_hash" in item else item.get("hash")
                if h_val is not None:
                    node_dep_hashes[str(item["id"])] = str(h_val)
    else:
        node_dep_hashes = None

    if (
        not isinstance(topo_order, list)
        or not isinstance(waves, list)
        or node_dep_hashes is None
        or not isinstance(plan_dep_hash, str)
    ):
        return None, "incomplete_native_payload"

    return (
        {
            "topo_order": [str(x) for x in topo_order],
            "waves": [[str(x) for x in w] for w in waves if isinstance(w, list)],
            "node_dep_hashes": node_dep_hashes,
            "plan_dep_hash": plan_dep_hash,
        },
        None,
    )


def schedule_dag_s0(
    plan_id: str,
    nodes: Sequence[DagNode | Mapping[str, Any]],
    *,
    force_python: bool = False,
    repo_root: Path | str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Topologically schedule a DAG and compute dependency hashes via Blood S0 or Python fallback."""
    t0 = time.perf_counter()
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise DagValidationError(f"plan_id must be a non-empty string, got {plan_id!r}")

    node_list: list[DagNode] = [
        item if isinstance(item, DagNode) else DagNode.from_dict(item) for item in nodes
    ]

    backend = blood_motif_bridge.BACKEND_PYTHON
    fallback_reason: str | None = None
    scheduled: dict[str, Any] | None = None

    if not force_python:
        bin_path, bin_source = blood_motif_bridge.resolve_smartscript_dag_s0_binary(
            repo_root=repo_root
        )
        if bin_path is not None:
            native_res, native_err = _invoke_native_dag_topo(
                bin_path,
                plan_id,
                node_list,
                timeout_s=timeout_s,
            )
            if native_res is not None:
                scheduled = native_res
                backend = blood_motif_bridge.BACKEND_BLOOD
            else:
                fallback_reason = native_err
        else:
            fallback_reason = bin_source

    if scheduled is None:
        scheduled = _schedule_dag_python(plan_id, node_list)
        backend = blood_motif_bridge.BACKEND_PYTHON

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": True,
        "backend": backend,
        "fallback_reason": fallback_reason,
        "plan_id": plan_id,
        "topo_order": scheduled["topo_order"],
        "waves": scheduled["waves"],
        "node_dep_hashes": scheduled["node_dep_hashes"],
        "plan_dep_hash": scheduled["plan_dep_hash"],
        "elapsed_ms": elapsed_ms,
    }


def compute_dependency_hashes(
    plan: DagPlan,
    *,
    force_python: bool = False,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Compute and cache deterministic dependency hashes for a compiled ``DagPlan``."""
    t0 = time.perf_counter()
    c_hash = plan.canonical_hash()
    cache_key = (c_hash, bool(force_python))
    cached = _DEP_HASH_CACHE.get(cache_key)
    if cached is not None:
        hit = copy.deepcopy(cached)
        hit["cache_hit"] = True
        hit["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return hit

    scheduled = schedule_dag_s0(
        plan.plan_id,
        plan.nodes,
        force_python=force_python,
        repo_root=repo_root,
    )
    entry = {
        "ok": True,
        "plan_id": plan.plan_id,
        "canonical_hash": c_hash,
        "backend": scheduled["backend"],
        "fallback_reason": scheduled["fallback_reason"],
        "topo_order": list(scheduled["topo_order"]),
        "waves": [list(w) for w in scheduled["waves"]],
        "node_dep_hashes": dict(scheduled["node_dep_hashes"]),
        "plan_dep_hash": scheduled["plan_dep_hash"],
        "cache_hit": False,
        "elapsed_ms": scheduled["elapsed_ms"],
    }
    _DEP_HASH_CACHE[cache_key] = copy.deepcopy(entry)
    return entry


def crystallize_trajectory_to_dag(
    tokens: Sequence[str],
    *,
    plan_id: str = "crystallized-trajectory",
    min_ngram: int = 2,
    max_ngram: int = 4,
    min_support: int = 2,
    top: int = 1,
    force_python: bool = False,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Crystallize a recurring action motif from ``tokens`` into a compiled ``DagPlan``."""
    mined = blood_motif_bridge.crystallize_motifs_s0(
        tokens,
        min_ngram=min_ngram,
        max_ngram=max_ngram,
        min_support=min_support,
        top=top,
        force_python=force_python,
        repo_root=repo_root,
    )
    motifs = mined["motifs"]
    if not motifs:
        return {
            "ok": True,
            "backend": mined["backend"],
            "fallback_reason": mined["fallback_reason"],
            "plan": None,
            "plan_dict": None,
            "dep_hashes": None,
            "motifs": [],
            "graduation_candidates": mined["graduation_candidates"],
        }

    top_motif = motifs[0]
    ngram = list(top_motif["ngram"])
    nodes: list[DagNode] = []
    for idx, action in enumerate(ngram):
        deps: tuple[str, ...] = (f"step_{idx - 1}",) if idx > 0 else ()
        nodes.append(
            DagNode(
                id=f"step_{idx}",
                kind="det",
                depends_on=deps,
                spec={
                    "command": action,
                    "action": action,
                    "step_index": idx,
                },
            )
        )

    plan = compile_dag(
        plan_id=plan_id,
        nodes=nodes,
        metadata={
            "source_motif_key": top_motif["key"],
            "motif_support": top_motif["count"],
            "motif_score": top_motif["score"],
        },
    )
    dep_hashes = compute_dependency_hashes(
        plan,
        force_python=force_python,
        repo_root=repo_root,
    )
    return {
        "ok": True,
        "backend": mined["backend"],
        "fallback_reason": mined["fallback_reason"],
        "plan": plan,
        "plan_dict": plan.to_dict(),
        "dep_hashes": dep_hashes,
        "motifs": motifs,
        "graduation_candidates": mined["graduation_candidates"],
    }


# ---------------------------------------------------------------------------
# CLI Self-Verification: --verify-ir-roundtrip
# ---------------------------------------------------------------------------


def _run_verify_ir_roundtrip() -> dict[str, Any]:
    fake_sha = "a" * 64
    nodes = [
        DagNode(id="n_det", kind="det", spec={"command": "echo ok"}),
        DagNode(
            id="n_jev",
            kind="jev_s1",
            depends_on=("n_det",),
            spec={"wire_type": "noul", "trigger": "on_artifact_ready"},
        ),
        DagNode(
            id="n_esc",
            kind="escalate_s2",
            depends_on=("n_jev",),
            spec={"tier": "peer_sniper"},
        ),
        DagNode(
            id="n_call",
            kind="call",
            depends_on=("n_esc",),
            spec={"ref": f"sub/check@sha256:{fake_sha}"},
        ),
        DagNode(
            id="n_seq",
            kind="seq",
            depends_on=("n_call",),
            spec={"children": ["n_det", "n_jev"]},
        ),
        DagNode(
            id="n_par",
            kind="parallel",
            depends_on=("n_seq",),
            spec={},
        ),
        DagNode(
            id="n_branch",
            kind="branch",
            depends_on=("n_par",),
            spec={"routes": {"proceed": "n_map", "revise": "n_try"}},
        ),
        DagNode(
            id="n_map",
            kind="map",
            depends_on=("n_branch",),
            spec={},
        ),
        DagNode(
            id="n_try",
            kind="try_fallback",
            depends_on=("n_branch",),
            spec={"has_committed": True, "post_commit_deopt": True},
        ),
    ]
    plan = compile_dag("verify-roundtrip", nodes)
    d1 = plan.to_dict()
    reordered = {k: d1[k] for k in reversed(list(d1.keys()))}
    assert canonical_hash(d1) == canonical_hash(reordered), "hash instability on key reorder"
    plan2 = DagPlan.from_dict(d1)
    assert plan2.to_dict() == d1, "roundtrip mismatch"
    assert plan2.canonical_hash() == plan.canonical_hash()

    # Cycle detection
    try:
        compile_dag(
            "cycle",
            [
                DagNode(id="a", kind="det", depends_on=("b",), spec={"ref": "x"}),
                DagNode(id="b", kind="det", depends_on=("a",), spec={"ref": "y"}),
            ],
        )
        raise AssertionError("cycle was not rejected")
    except DagValidationError:
        pass

    # G9 static ban on jev_s1 timer triggers
    try:
        DagNode(id="bad_timer", kind="jev_s1", spec={"wire_type": "choice", "trigger": "cron"})
        raise AssertionError("G9 timer trigger was not rejected")
    except DagValidationError:
        pass
    DagNode(id="ok_jev", kind="jev_s1", spec={"wire_type": "box", "trigger": "event"})

    # jev_s1 wire type validation
    try:
        DagNode(id="bad_wire", kind="jev_s1", spec={"wire_type": "json"})
        raise AssertionError("jev_s1 json wire_type was not rejected")
    except DagValidationError:
        pass
    for wt in ALLOWED_JEV_WIRE_TYPES:
        DagNode(id=f"ok_{wt}", kind="jev_s1", spec={"wire_type": wt})

    # G8 reducer across all permutations
    for perm in itertools.permutations(G8_VERDICT_ORDER):
        res = reduce_g8_verdicts(perm)
        assert res.verdict == "revise" and res.deeper_class is True
    assert reduce_g8_verdicts(["proceed", "proceed"]).deeper_class is False
    assert reduce_g8_verdicts(["proceed", "hold"]).verdict == "hold"
    assert reduce_g8_verdicts(["proceed", "hold"]).deeper_class is True
    assert reduce_g8_verdicts(["proceed", "escalate"]).verdict == "escalate"

    # Rev 28 defaults and adaptive resolver
    par_node = next(n for n in plan.nodes if n.id == "n_par")
    map_node = next(n for n in plan.nodes if n.id == "n_map")
    assert par_node.spec["max_concurrency"] is None
    assert map_node.spec["max_items"] is None
    assert map_node.spec["max_concurrency"] is None
    adaptive = resolve_adaptive_concurrency()
    assert adaptive["adaptive"] is True and adaptive["effective_concurrency"] >= 1

    # Rev 31 + G7 dynamic escalate_s2 resolution
    esc_route = resolve_escalate_s2_route()
    assert esc_route["ordering"] == "size_before_cost"

    # try_fallback preserves committed semantics
    try_node = next(n for n in plan.nodes if n.id == "n_try")
    assert try_node.spec["has_committed"] is True
    assert try_node.spec["post_commit_deopt"] is True

    # Lift adapter registry
    assert PLAN_SCHEMA_VERSION in list_lift_adapters()
    legacy_raw = {"schema_version": "step_list", "steps": [{"id": "s1", "command": "echo hi"}]}
    legacy_copy = copy.deepcopy(legacy_raw)
    lifted = lift_plan(legacy_raw)
    assert legacy_raw == legacy_copy, "legacy input mutated"
    assert lifted.schema_version == PLAN_SCHEMA_VERSION

    return {
        "status": "ok",
        "schema_version": PLAN_SCHEMA_VERSION,
        "node_count": len(plan.nodes),
        "canonical_hash": plan.canonical_hash(),
        "adaptive_source": adaptive["source"],
        "escalate_s2_status": esc_route["status"],
        "lift_adapters": list(list_lift_adapters()),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="smartscript.v2 Hybrid DAG IR CLI")
    parser.add_argument(
        "--verify-ir-roundtrip",
        action="store_true",
        help="Run built-in DAG IR roundtrip and safety invariant self-checks.",
    )
    args = parser.parse_args(argv)
    if args.verify_ir_roundtrip:
        receipt = _run_verify_ir_roundtrip()
        print(json.dumps(receipt, sort_keys=True))
        return 0
    parser.print_help()
    return 0


__all__ = [
    "PLAN_SCHEMA_VERSION",
    "ACTIVE_NODE_KINDS",
    "NODE_KIND_ALIASES",
    "OPTIONAL_NODE_KINDS",
    "ALL_NODE_KINDS",
    "ALLOWED_JEV_WIRE_TYPES",
    "ALLOWED_EMBEDDED_S2_OUTPUT_MODES",
    "ALLOWED_EMBEDDED_S2_FALLBACK_KINDS",
    "DEFAULT_EMBEDDED_S2_MODEL",
    "ALLOWED_MULTIMODAL_S2_ROLES",
    "ALLOWED_GHOST_HANDS_CHANNELS",
    "ALLOWED_MODALITIES",
    "ALLOWED_DEOPT_DRIFT_ACTIONS",
    "DEFAULT_DEOPT_POLICY",
    "G8_VERDICT_PRECEDENCE",
    "G8_VERDICT_ORDER",
    "DagValidationError",
    "G8ReducerResult",
    "DagNode",
    "DagPlan",
    "LiftAdapter",
    "canonical_json_dumps",
    "canonical_hash",
    "reduce_g8_verdicts",
    "resolve_adaptive_concurrency",
    "resolve_embedded_s2_default_model",
    "load_gear_shifting_module",
    "build_ordinal_fit_views",
    "resolve_escalate_s2_route",
    "compile_dag",
    "schedule_dag_s0",
    "compute_dependency_hashes",
    "crystallize_trajectory_to_dag",
    "register_lift_adapter",
    "get_lift_adapter",
    "list_lift_adapters",
    "lift_plan",
]


if __name__ == "__main__":
    raise SystemExit(main())
