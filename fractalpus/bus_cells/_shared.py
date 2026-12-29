"""Shared helpers, constants, locking, and ``org_bus`` proxy for ``fractalpus.bus_cells``."""
from __future__ import annotations

import contextlib
import json
import math  # noqa: F401
import os
import pathlib
import re
import sys
import threading
import time
import urllib.error
import urllib.request  # noqa: F401
from datetime import datetime, timedelta, timezone  # noqa: F401
from typing import Any

from . import _deps

_LAZY_CONFIG_LOCK = threading.RLock()


def _shared_dep(name: str) -> Any:
    """Resolve a dependency from ``_shared`` (if monkeypatched) or dynamically from ``_deps``."""
    mod_globals = globals()
    if name in mod_globals:
        return mod_globals[name]
    return getattr(_deps, name)

_ORG_BUS_MOD: Any | None = None


def set_org_bus_module(mod: Any) -> None:
    """Register the facade ``org_bus`` module so cells can honor monkeypatching."""
    global _ORG_BUS_MOD
    _ORG_BUS_MOD = mod


def get_org_bus() -> Any | None:
    """Return the registered ``org_bus`` facade module (or ``None`` if unset)."""
    return _ORG_BUS_MOD


def _ob_attr(name: str, default: Any = None) -> Any:
    ob = _ORG_BUS_MOD
    if ob is not None and hasattr(ob, name):
        return getattr(ob, name)
    return default


_DEFAULT_L3_MODEL = "gemini-helium-medium"
_DEFAULT_L3_SUBAGENT_MODEL = "gemini-helium-medium"
_DEPTH_EXCEEDED_RE = re.compile(r"^(?:l|level[-_\s]?)?([4-9]|\d{2,})$", re.IGNORECASE)
_MANIFEST_THREAD_LOCKS_GUARD = threading.Lock()
_MANIFEST_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _safe_dict(val: Any) -> dict[str, Any]:
    """Return `val` if it is a dict, otherwise an empty dict."""
    return val if isinstance(val, dict) else {}


def _safe_list(val: Any) -> list[Any]:
    """Return `val` if it is a list, otherwise an empty list."""
    return val if isinstance(val, list) else []


def _norm_branch_ref(raw: Any) -> str:
    """Strip whitespace and normalize leading `refs/heads/` from a git branch ref."""
    branch = str(raw or "").strip()
    branch = branch.removeprefix("refs/heads/")
    return branch


def _is_shift_ended_title(title: Any) -> bool:
    """Return True if a conversation or card title carries the `[SHIFT-ENDED]` marker."""
    return "[SHIFT-ENDED]" in str(title or "").upper()


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    _shared_dep("org_bus_supervisor")._atomic_write_json(path, obj)


def _get_manifest_thread_lock(lock_path: pathlib.Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _MANIFEST_THREAD_LOCKS_GUARD:
        lk = _MANIFEST_THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _MANIFEST_THREAD_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def _manifest_file_lock(
    manifest_path: pathlib.Path,
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.02,
):
    """Cross-process + intra-process exclusive advisory lock for manifest RMW writes."""
    resolved = pathlib.Path(manifest_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = resolved.parent / f".{resolved.name}.lock"
    tlock = _get_manifest_thread_lock(lock_path)
    deadline = time.monotonic() + max(0.05, float(timeout))
    with tlock, lock_path.open("a+b") as fh:
        locked = False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring manifest lock for {resolved} after {timeout:.1f}s"
                        )
                    time.sleep(poll_interval)
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _update_manifest_record_locked(
    reg_path: pathlib.Path,
    *,
    proj_id: str,
    slot: str,
    rec: dict[str, Any],
    conversation_id: str = "",
    require_match: bool = False,
) -> None:
    """Atomically upsert `rec` in `reg_path` under cross-process lock.

    When `conversation_id` is provided, matches ONLY that exact `conversation_id`
    (never falling back to `slot`), so a late finalizer cannot overwrite a newer
    conversation on the same slot. When `require_match=True`, raises `RuntimeError`
    if no matching record exists instead of appending.
    """
    cid_val = str(conversation_id or "").strip()
    strip_fn = _ob_attr("_strip_reservation_metadata")
    clean_rec = strip_fn(rec) if callable(strip_fn) else dict(rec)
    lock_fn = _ob_attr("_manifest_file_lock", _manifest_file_lock)
    write_fn = _ob_attr("_atomic_write_json", _atomic_write_json)
    with lock_fn(reg_path):
        if reg_path.is_file():
            loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
            reg = loaded if isinstance(loaded, dict) else {"project_id": proj_id, "conversations": []}
        else:
            if require_match:
                raise RuntimeError(
                    f"Lost manifest record ownership for slot {slot!r}"
                    + (f" (conversation_id={cid_val!r})" if cid_val else "")
                    + f"; manifest file not found: {reg_path}"
                )
            reg = {"project_id": proj_id, "conversations": []}
        if not reg.get("project_id") and proj_id:
            reg["project_id"] = proj_id
        convs = _safe_list(reg.get("conversations"))
        updated_convs: list[dict[str, Any]] = []
        replaced = False
        for c in convs:
            if not isinstance(c, dict):
                continue
            if cid_val:
                is_match = str(c.get("conversation_id") or "").strip() == cid_val
            else:
                is_match = c.get("slot") == slot
            if is_match:
                if not replaced:
                    updated_convs.append(clean_rec)
                    replaced = True
                continue
            updated_convs.append(c)
        if not replaced:
            if require_match:
                raise RuntimeError(
                    f"Lost manifest record ownership for slot {slot!r}"
                    + (f" (conversation_id={cid_val!r})" if cid_val else "")
                    + "; refusing to overwrite or append stale record."
                )
            updated_convs.append(clean_rec)
        reg["conversations"] = updated_convs
        write_fn(reg_path, reg)


VALID_BUS_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker")
VALID_DELEGATION_MODES: frozenset[str] = frozenset({"direct_sniper", "mode_a", "mode_b", "hybrid", "none"})


def normalize_bus_level(raw: str | None, default: str = "l0") -> str:
    """Normalize level (l0|l1|l2|l3|worker) and hard-reject L4+ (depth > 3) with ValueError."""
    val = str(raw or "").strip().lower()
    if not val:
        return default
    m = _DEPTH_EXCEEDED_RE.match(val)
    if m:
        depth = m.group(1)
        raise ValueError(
            f"Unsupported hierarchy depth {raw!r} (L{depth}): Fractalpus strictly caps depth at L3 "
            "(L0 -> L1 -> L2 -> L3). L4+ is forbidden."
        )
    if val in ("0", "l0", "level0", "level-0", "level_0"):
        return "l0"
    if val in ("1", "l1", "level1", "level-1", "level_1"):
        return "l1"
    if val in ("2", "l2", "level2", "level-2", "level_2"):
        return "l2"
    if val in ("3", "l3", "level3", "level-3", "level_3"):
        return "l3"
    if val in ("worker", "swarm", "swarm_worker", "specialist"):
        return "worker"
    return _shared_dep("pcp_engine").normalize_level(raw, default=default)


def _format_level_display(norm_lvl: str) -> str:
    return "worker" if norm_lvl == "worker" else norm_lvl.upper()


def _infer_level_and_role(slot: str = "", tags: list[str] | None = None, title: str = "") -> tuple[str, str]:
    inferred_lvl, inferred_role = _shared_dep("pcp_engine").infer_level_and_role(slot=slot, tags=tags, title=title)
    slot_l = str(slot or "").lower()
    tags_l = " ".join(str(t) for t in (tags or [])).lower()
    title_l = str(title or "").lower()
    l3_re = re.compile(r"(?:^|[^a-z0-9])(?:l3|level3|level-3|level_3)(?:$|[^a-z0-9])")
    l012_re = re.compile(
        r"(?:^|[^a-z0-9])(?:l0|l1|l2|level0|level1|level2|level-0|level-1|level-2|level_0|level_1|level_2)(?:$|[^a-z0-9])"
    )
    for txt in (slot_l, tags_l, title_l):
        if l3_re.search(txt):
            return "l3", inferred_role
        if l012_re.search(txt):
            break
    return inferred_lvl, inferred_role


def _resolve_tier_model_safe(
    tier: str,
    *,
    cfg: dict[str, Any] | None = None,
    cwd: pathlib.Path | None = None,
) -> str:
    """Resolve model tier safely with Wave-6A-compatible defaults for l3 / l3_subagent."""
    cl = _shared_dep("config_loader")
    loaded = cfg if cfg is not None else cl.load_config(cwd)
    key = str(tier or "").strip().lower()
    models = loaded.get("models") if isinstance(loaded.get("models"), dict) else {}
    if key == "l3":
        raw = str(models.get("l3") or _DEFAULT_L3_MODEL).strip()
        return cl.resolve_model_alias(raw, loaded)
    if key == "l3_subagent":
        raw = str(models.get("l3_subagent") or _DEFAULT_L3_SUBAGENT_MODEL).strip()
        return cl.resolve_model_alias(raw, loaded)
    return cl.resolve_model(key, cfg=loaded)


def _resolve_default_model_for_import(tier: str, cfg: dict[str, Any]) -> str:
    """Resolve a tier model for module-level defaults without aborting non-launch commands (e.g., retire)."""
    try:
        return _resolve_tier_model_safe(tier, cfg=cfg)
    except ValueError:
        cl = _shared_dep("config_loader")
        models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
        key = str(tier or "").strip().lower()
        raw = str(models.get(key) or "").strip()
        return cl.resolve_model_alias(raw, cfg) if raw else ""


# Single-source defaults loaded lazily from fractalpus.config.json via PEP 562 __getattr__.
_LAZY_CONFIG_ATTRS: frozenset[str] = frozenset({
    "_DEFAULT_CFG",
    "DEFAULT_MODELS_BY_LEVEL",
    "ALLOWED_CHILD_MODELS",
    "ALLOWED_L0_MODELS",
    "BANNED_MODEL_SUBSTRINGS",
    "UNIVERSAL_BANNED_SUBSTRINGS",
    "DEFAULT_SNIPER_MAX_FILES",
    "MAX_SNIPER_FILES",
})


def _populate_lazy_config_defaults() -> None:
    cl = _shared_dep("config_loader")
    default_cfg = cl.load_config()
    default_sniper_max = _canonical_sniper_max_files()
    mod_globals = globals()
    mod_globals.setdefault("_DEFAULT_CFG", default_cfg)
    mod_globals.setdefault(
        "DEFAULT_MODELS_BY_LEVEL",
        {
            "l0": _resolve_default_model_for_import("l0", default_cfg),
            "l1": _resolve_default_model_for_import("l1", default_cfg),
            "l2": _resolve_default_model_for_import("l2", default_cfg),
            "l3": _resolve_default_model_for_import("l3", default_cfg),
            "worker": _resolve_default_model_for_import("worker", default_cfg),
        },
    )
    mod_globals.setdefault("ALLOWED_CHILD_MODELS", cl.resolve_allowed_models(allow_l0=False, cfg=default_cfg))
    mod_globals.setdefault("ALLOWED_L0_MODELS", cl.resolve_allowed_models(allow_l0=True, cfg=default_cfg))
    mod_globals.setdefault("BANNED_MODEL_SUBSTRINGS", cl.resolve_banned_substrings(allow_l0=False, cfg=default_cfg))
    mod_globals.setdefault("UNIVERSAL_BANNED_SUBSTRINGS", cl.resolve_banned_substrings(allow_l0=True, cfg=default_cfg))
    mod_globals.setdefault("DEFAULT_SNIPER_MAX_FILES", default_sniper_max)
    mod_globals.setdefault("MAX_SNIPER_FILES", default_sniper_max)
CANONICAL_TERMINAL_STATUSES = frozenset({
    "completed",
    "partial",
    "completed_partial",
    "blocked",
    "blocked_partial",
    "failed",
    "cancelled",
})
VALID_DONE_STATUSES = CANONICAL_TERMINAL_STATUSES | frozenset({"done", "handoff_requested"})
VALID_TRIGGER_LEVELS = frozenset({"yellow", "red", "phase_boundary", "emergency_recovery"})
VALID_VERIFICATION_TIERS = frozenset({"unit_verified", "live_verified"})

REQUIRED_DONE_KEYS = ("slot", "status", "conversation_id", "deliverable_path", "completed_utc")
STRICT_REQUIRED_DONE_KEYS = (
    "slot",
    "role",
    "level",
    "model",
    "status",
    "conversation_id",
    "deliverable_path",
    "completed_utc",
    "gh_issue_updated",
)
REQUIRED_HANDOFF_KEYS = (
    "schema_version",
    "shift_id",
    "role_level",
    "conversation_id",
    "parent_conversation_id",
    "handoff_utc",
    "trigger_level",
    "trigger_reasons",
    "original_intent_verbatim",
    "verified_receipts",
    "active_state",
    "rejected_paths",
    "unresolved_tensions",
    "first_three_moves",
)

INACTIVE_ENTRY_STATUSES = CANONICAL_TERMINAL_STATUSES | frozenset({"retired", "closed"})
TERMINAL_SHIFT_STATUSES = INACTIVE_ENTRY_STATUSES | frozenset({"done"})
COMPOSABLE_ROLES: tuple[str, ...] = (
    "coordinator",
    "chief_of_staff",
    "researcher",
    "mutation_verifier",
    "architect",
    "blood_worker",
    "builder",
    "verifier",
    "integrator",
    "skeptic",
)
CHEAP_WORKER_ROLES = frozenset({
    "chief_of_staff",
    "researcher",
    "recon",
    "research",
    "hygiene",
    "docs",
    "chore",
    "triage",
    "scout",
    "verifier",
})
_PCP_ENGINE_ROLE_FALLBACKS: dict[str, str] = {
    "chief_of_staff": "coordinator",
    "integrator": "coordinator",
    "architect": "researcher",
    "verifier": "skeptic",
    "mutation_verifier": "skeptic",
    "blood_worker": "builder",
}
def _parse_sniper_max_files_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    if isinstance(val, str):
        try:
            parsed = int(val.strip())
        except ValueError:
            return None
        return parsed if parsed >= 1 else None
    return None


def _extract_sniper_max_files(cfg: Any) -> int | None:
    if not isinstance(cfg, dict):
        return None
    for section_name in ("topology", "adaptive_topology"):
        section = cfg.get(section_name)
        if not isinstance(section, dict):
            continue
        parsed = _parse_sniper_max_files_int(section.get("sniper_max_files"))
        if parsed is not None:
            return parsed
    return None


def _canonical_sniper_max_files() -> int:
    cl = _shared_dep("config_loader")
    plugin_defaults: dict[str, Any] | None = None
    if hasattr(cl, "resolve_plugin_root") and hasattr(cl, "_read_json_dict"):
        plugin_cfg_path = cl.resolve_plugin_root() / "fractalpus.config.json"
        loaded = cl._read_json_dict(plugin_cfg_path)
        if isinstance(loaded, dict):
            plugin_defaults = loaded
    for cfg in (plugin_defaults, getattr(cl, "_FALLBACK_DEFAULTS", None)):
        val = _extract_sniper_max_files(cfg)
        if val is not None:
            return val
    return 20


def resolve_sniper_max_files_shared(
    cwd: str | pathlib.Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    include_repo_root_config: bool = True,
    strict_plugin_default: bool = False,
) -> int:
    """Single source of truth for resolving `sniper_max_files` across planner and bus.

    Inspects each config layer independently (highest -> lowest) so a lower layer's
    `topology.sniper_max_files` default never shadows a higher layer's documented
    `adaptive_topology.sniper_max_files` override.
    """
    default_sniper_max = sys.modules[__name__].DEFAULT_SNIPER_MAX_FILES
    if cfg is not None:
        if not isinstance(cfg, dict):
            return default_sniper_max
        parsed = _extract_sniper_max_files(cfg)
        return parsed if parsed is not None else default_sniper_max

    cl = _shared_dep("config_loader")

    def _read_layer_val(path: pathlib.Path) -> int | None:
        if not hasattr(cl, "_read_json_dict"):
            return None
        return _extract_sniper_max_files(cl._read_json_dict(path))

    explicit_cfg = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_cfg:
        val = _read_layer_val(pathlib.Path(explicit_cfg))
        if val is not None:
            return val

    repo_root_path = pathlib.Path(cwd) if cwd else None
    repo_candidates: list[pathlib.Path] = []
    if repo_root_path is not None:
        repo_candidates.append(repo_root_path)
    if hasattr(cl, "find_repo_root"):
        detected = cl.find_repo_root(repo_root_path)
        if detected is not None and detected not in repo_candidates:
            repo_candidates.append(detected)
        if detected is not None:
            disable_inherit = (
                cl._is_truthy_env("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT")
                if hasattr(cl, "_is_truthy_env")
                else os.environ.get("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "").strip().lower()
                in {"1", "true", "yes", "on"}
            )
            if not disable_inherit and hasattr(cl, "resolve_primary_repo_root"):
                primary = cl.resolve_primary_repo_root(detected)
                if primary is not None and primary not in repo_candidates:
                    repo_candidates.append(primary)

    for cur_root in repo_candidates:
        for fname in ("fractalpus.local.json", "fractalpus.json", "ORG_CONFIG.json"):
            val = _read_layer_val(cur_root / ".ops" / fname)
            if val is not None:
                return val

    if hasattr(cl, "_default_user_config_paths"):
        for ucfg_path in reversed(cl._default_user_config_paths()):
            val = _read_layer_val(ucfg_path)
            if val is not None:
                return val

    if include_repo_root_config and repo_root_path is not None:
        val = _read_layer_val(repo_root_path / "fractalpus.config.json")
        if val is not None:
            return val

    if strict_plugin_default:
        from fractalpus._paths import get_plugin_root

        cfg_path = get_plugin_root() / "fractalpus.config.json"
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {cfg_path}, got {type(data).__name__}")
        val = _extract_sniper_max_files(data)
        if val is not None:
            return val
        raise ValueError(
            f"Missing or invalid positive integer sniper_max_files in {cfg_path} "
            "(expected under 'topology' or 'adaptive_topology')."
        )

    return _canonical_sniper_max_files()


RESERVATION_TTL_SECONDS = 120

_MINIMAL_MANIFEST_EXAMPLE: dict[str, Any] = {
    "conversations": [
        {
            "slot": "lane_1",
            "brief_file": "briefs/lane_1.md",
            "owned_globs": ["scripts/..."],
            "epic_issue": 123,
            "ticket_issue": 456,
        }
    ]
}
_MINIMAL_MANIFEST_HINT = (
    'Minimal manifest: {"conversations": [{"slot": "lane_1", "brief_file": "briefs/lane_1.md", '
    '"owned_globs": ["scripts/..."], "epic_issue": 123, "ticket_issue": 456}]}'
)


def _find_org_config(start: pathlib.Path | None = None) -> dict[str, Any]:
    return _shared_dep("config_loader").load_config(start)


def resolve_project_id(explicit: str = "", manifest: dict[str, Any] | None = None, cwd: pathlib.Path | None = None) -> str:
    find_cfg_fn = _ob_attr("_find_org_config", _find_org_config)
    for cand in (
        explicit.strip(),
        os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
        str(find_cfg_fn(cwd).get("antigravity_project_id") or "").strip(),
        str((manifest or {}).get("project_id") or "").strip(),
    ):
        if cand:
            return cand
    raise RuntimeError(
        "Could not resolve Antigravity project_id. Pass `--project-id`, ensure `ANTIGRAVITY_PROJECT_ID` is set, "
        "or record `antigravity_project_id` in `<repo>/.ops/fractalpus.json` (or legacy `.ops/ORG_CONFIG.json`)."
    )


def __getattr__(name: str) -> Any:
    if name in _LAZY_CONFIG_ATTRS:
        with _LAZY_CONFIG_LOCK:
            if name not in globals():
                _populate_lazy_config_defaults()
            return globals()[name]
    try:
        # Forward dynamically to _deps without caching in _shared.__dict__ so
        # monkeypatch.setattr(_deps, ...) is always visible through _shared.
        return getattr(_deps, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_CONFIG_ATTRS) | set(dir(_deps)))
