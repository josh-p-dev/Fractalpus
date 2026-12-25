"""Canonical shared stdlib-only evaluation arena kernel.

Deduplicates overlapping math, integrity hashing, prompt sanitization,
model-family normalization, budget parity, and local arena module loading
helpers across ``fractalpus/arena/`` and ``fractalpus/frontier_arena_v2.py``.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

__all__ = [
    "FORBIDDEN_PROMPT_KEYS",
    "INERT_AST_KEY_PREFIXES",
    "canonical_json",
    "canonical_json_sha256",
    "canonical_sha256",
    "check_budget_parity",
    "load_local_arena_module",
    "normalize_model_family",
    "sanitize_prompt_obj",
    "strip_inert_ast_keys",
    "utc_now_iso",
    "validate_min_trials",
    "wilson_lower_bound",
    "wilson_score_interval",
]

FORBIDDEN_PROMPT_KEYS: frozenset[str] = frozenset(
    {"witness_solution", "contamination_canary"}
)
INERT_AST_KEY_PREFIXES: tuple[str, ...] = ("_noop", "_pad", "_comment", "_meta")


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(obj: Any, *, default: Any = None) -> str:
    """Serialize ``obj`` to deterministic canonical JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=default,
    )


def canonical_sha256(obj: Any) -> str:
    """Compute SHA-256 hex digest of a string directly or a canonical JSON object."""
    payload = obj if isinstance(obj, str) else canonical_json(obj)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonical_json_sha256(payload: Any) -> str:
    """Compute SHA-256 hex digest of ``canonical_json(payload, default=str)``."""
    raw = canonical_json(payload, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_prompt_obj(
    obj: Any,
    *,
    forbidden_keys: frozenset[str] = FORBIDDEN_PROMPT_KEYS,
    case_insensitive: bool = True,
) -> Any:
    """Recursively deep-copy JSON-like objects and strip forbidden keys."""
    lowered_keys = (
        frozenset(k.lower() for k in forbidden_keys)
        if case_insensitive
        else forbidden_keys
    )

    def _sanitize(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                copy.deepcopy(k): _sanitize(v)
                for k, v in value.items()
                if not (
                    isinstance(k, str)
                    and (
                        (k.lower() in lowered_keys)
                        if case_insensitive
                        else (k in forbidden_keys)
                    )
                )
            }
        if isinstance(value, list):
            return [_sanitize(item) for item in value]
        if isinstance(value, tuple):
            return tuple(_sanitize(item) for item in value)
        return copy.deepcopy(value)

    return _sanitize(obj)


def strip_inert_ast_keys(
    obj: Any, *, prefixes: tuple[str, ...] = INERT_AST_KEY_PREFIXES
) -> Any:
    """Recursively strip inert padding keys before canonical AST hashing."""
    lowered_prefixes = tuple(p.lower() for p in prefixes)

    def _strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: _strip(v)
                for k, v in value.items()
                if not (
                    isinstance(k, str) and k.lower().startswith(lowered_prefixes)
                )
            }
        if isinstance(value, list):
            return [_strip(item) for item in value]
        if isinstance(value, tuple):
            return tuple(_strip(item) for item in value)
        return value

    return _strip(obj)


def validate_min_trials(value: Any) -> int:
    """Validate that ``min_trials`` is a strict int >= 1 (rejects bool)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"min_trials must be a strict int >= 1, got {value!r}")
    return value


def _canonical_family_fallback(stripped: str) -> str:
    if stripped.startswith("gemini"):
        return "gemini"
    if stripped.startswith("gpt"):
        return "gpt"
    if stripped.startswith("claude") or stripped.startswith("anthropic"):
        return "claude"
    if stripped.startswith("llama"):
        return "llama"
    if stripped.startswith("mistral"):
        return "mistral"
    if stripped.startswith("qwen"):
        return "qwen"
    if stripped.startswith("deepseek"):
        return "deepseek"
    return re.split(r"[-_:/\s]", stripped, maxsplit=1)[0]


def normalize_model_family(model_family: str) -> str:
    """Normalize model family name to its canonical prefix."""
    normalized = (model_family or "").strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1].strip()
    try:
        from fractalpus.quorum_policy import _canonical_model_family

        return _canonical_model_family(normalized)
    except ImportError:
        return _canonical_family_fallback(normalized)


def wilson_score_interval(
    wins: int, total: int, z: float = 1.96
) -> tuple[float, float]:
    """Compute the Wilson score confidence interval ``(lower, upper)``."""
    if total <= 0:
        return (0.0, 0.0)
    if wins < 0 or wins > total:
        raise ValueError(f"wins ({wins}) must be in [0, total ({total})]")
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = p + z2 / (2.0 * total)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    return (max(0.0, (center - margin) / denom), min(1.0, (center + margin) / denom))


def wilson_lower_bound(wins: int, total: int, z: float = 1.96) -> float:
    """Compute the Wilson score lower bound for a binomial proportion."""
    return wilson_score_interval(wins, total, z=z)[0]


def check_budget_parity(
    specialist_tokens: int, generalist_tokens: int, max_ratio: float = 0.05
) -> tuple[bool, float]:
    """Check whether specialist and generalist token budgets are within max_ratio parity."""
    if (
        isinstance(specialist_tokens, bool)
        or not isinstance(specialist_tokens, int)
        or specialist_tokens < 0
    ):
        raise ValueError(
            f"specialist_tokens must be a non-negative int, got {specialist_tokens!r}"
        )
    if (
        isinstance(generalist_tokens, bool)
        or not isinstance(generalist_tokens, int)
        or generalist_tokens < 0
    ):
        raise ValueError(
            f"generalist_tokens must be a non-negative int, got {generalist_tokens!r}"
        )
    if not math.isfinite(max_ratio) or max_ratio < 0.0:
        raise ValueError(
            f"max_ratio must be finite and >= 0.0, got {max_ratio!r}"
        )
    denom = max(specialist_tokens, generalist_tokens)
    if denom == 0:
        return (True, 0.0)
    ratio = abs(specialist_tokens - generalist_tokens) / denom
    return (ratio <= max_ratio, ratio)


def _is_module_within(mod: ModuleType, expected_dir: Path) -> bool:
    """Return True if ``mod`` originates from inside ``expected_dir``."""
    try:
        expected_resolved = expected_dir.resolve()
        mod_file = getattr(mod, "__file__", None)
        if mod_file:
            return Path(mod_file).resolve().is_relative_to(expected_resolved)
        mod_path = getattr(mod, "__path__", None)
        if mod_path:
            paths = list(mod_path)
            return bool(paths) and all(
                Path(p).resolve().is_relative_to(expected_resolved) for p in paths
            )
    except (OSError, TypeError, ValueError):
        return False
    return False


def _restore_fractalpus_modules(snapshot: dict[str, ModuleType]) -> None:
    """Restore snapshotted ``fractalpus`` entries in ``sys.modules``."""
    for name in list(sys.modules):
        if name == "fractalpus" or name.startswith("fractalpus."):
            sys.modules.pop(name, None)
    sys.modules.update(snapshot)


def _load_package_from_dir(pkg_name: str, pkg_dir: Path) -> ModuleType:
    """Load a package (or synthetic namespace package) from ``pkg_dir``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and _is_module_within(existing, pkg_dir):
        return existing
    init_py = pkg_dir / "__init__.py"
    if init_py.is_file():
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            init_py,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load package {pkg_name} from {init_py}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        spec.loader.exec_module(module)
        return module
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    return pkg


def load_local_arena_module(
    mod_name: str, repo_root: Path | None = None
) -> ModuleType:
    """Load ``fractalpus.arena.<mod_name>`` from ``<repo_root>/fractalpus/arena/``.

    Uses a snapshot-and-restore guard so standalone CLI invocations work even
    when ``PYTHONPATH=""`` or a foreign ``fractalpus`` package is already in
    ``sys.modules``.
    """
    full_name = f"fractalpus.arena.{mod_name}"
    resolved_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    pkg_dir = resolved_root / "fractalpus"
    arena_dir = pkg_dir / "arena"
    target = arena_dir / f"{mod_name}.py"
    if not target.is_file():
        raise ModuleNotFoundError(f"No module named {full_name!r}", name=full_name)

    existing_root = sys.modules.get("fractalpus")
    existing_arena = sys.modules.get("fractalpus.arena")
    existing_mod = sys.modules.get(full_name)
    if (
        existing_root is not None
        and _is_module_within(existing_root, pkg_dir)
        and existing_arena is not None
        and _is_module_within(existing_arena, arena_dir)
        and existing_mod is not None
        and _is_module_within(existing_mod, arena_dir)
    ):
        return existing_mod

    snapshot: dict[str, ModuleType] = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "fractalpus" or name.startswith("fractalpus.")
    }
    restore_arena_attr = False
    had_arena_attr = False
    old_arena_attr: object = None
    try:
        if existing_root is None or not _is_module_within(existing_root, pkg_dir):
            for name in list(sys.modules):
                if name == "fractalpus" or name.startswith("fractalpus."):
                    sys.modules.pop(name, None)
            root_pkg = _load_package_from_dir("fractalpus", pkg_dir)
        else:
            root_pkg = existing_root
            restore_arena_attr = True
            had_arena_attr = hasattr(root_pkg, "arena")
            old_arena_attr = getattr(root_pkg, "arena", None)

        arena_now = sys.modules.get("fractalpus.arena")
        if arena_now is None or not _is_module_within(arena_now, arena_dir):
            for name in list(sys.modules):
                if name == "fractalpus.arena" or name.startswith("fractalpus.arena."):
                    sys.modules.pop(name, None)
            arena_pkg = _load_package_from_dir("fractalpus.arena", arena_dir)
            setattr(root_pkg, "arena", arena_pkg)
        else:
            arena_pkg = arena_now

        loaded = sys.modules.get(full_name)
        if loaded is not None and _is_module_within(loaded, arena_dir):
            setattr(arena_pkg, mod_name, loaded)
            return loaded

        spec = importlib.util.spec_from_file_location(full_name, target)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load module {full_name} from {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        spec.loader.exec_module(module)
        setattr(arena_pkg, mod_name, module)
        return module
    except BaseException:
        _restore_fractalpus_modules(snapshot)
        if restore_arena_attr and existing_root is not None:
            if had_arena_attr:
                setattr(existing_root, "arena", old_arena_attr)
            else:
                try:
                    delattr(existing_root, "arena")
                except AttributeError:
                    pass
        raise
