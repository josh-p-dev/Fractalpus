"""Self-registering multi-harness local prompt harvester registry.

Drop-in harvester cells under ``fractalpus/intent_archaeology/harvesters/``
register themselves automatically via ``HARVESTER_SPEC`` or
``@register_harvester(...)`` — zero hardcoded switch statements or central
registries to edit when adding a new harness.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.airgap import (
    AIRGAP_REL_DIR,
    CORPUS_FILENAME,
    scrub_secrets_and_paths,
)


@dataclass(frozen=True)
class HarvestedPromptV1:
    """Normalized, scrubbed, repo-scoped human prompt record."""

    prompt_id: str
    source_harness: str
    session_id: str
    timestamp_utc: str
    text: str
    char_len: int
    redactions_applied: int = 0
    repo_root: str = ""
    source_file: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "HarvestedPromptV1",
            "prompt_id": self.prompt_id,
            "source_harness": self.source_harness,
            "session_id": self.session_id,
            "timestamp_utc": self.timestamp_utc,
            "text": self.text,
            "char_len": self.char_len,
            "redactions_applied": self.redactions_applied,
            "repo_root": self.repo_root,
            "source_file": self.source_file,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HarvestedPromptV1:
        text = str(data.get("text") or "")
        return cls(
            prompt_id=str(data.get("prompt_id") or ""),
            source_harness=str(data.get("source_harness") or ""),
            session_id=str(data.get("session_id") or ""),
            timestamp_utc=str(data.get("timestamp_utc") or ""),
            text=text,
            char_len=int(data.get("char_len") if data.get("char_len") is not None else len(text)),
            redactions_applied=int(data.get("redactions_applied") or 0),
            repo_root=str(data.get("repo_root") or ""),
            source_file=str(data.get("source_file") or ""),
        )


@dataclass(frozen=True)
class HarvesterScanResult:
    """Raw output from a single harness harvester cell."""

    harness: str
    prompts: tuple[HarvestedPromptV1, ...]
    files_scanned: int = 0
    matching_sessions: int = 0
    skipped_other_repo_sessions: int = 0
    roots_scanned: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class HarvesterSpec:
    """Self-registration specification for one local prompt harvester cell."""

    name: str
    description: str
    harvest_fn: Callable[..., HarvesterScanResult]
    aliases: tuple[str, ...] = field(default_factory=tuple)
    priority: int = 100


@dataclass(frozen=True)
class HarvestResult:
    """Aggregated, scrubbed, deduplicated, chronologically sorted harvest output."""

    repo_root: str
    prompts: tuple[HarvestedPromptV1, ...]
    harvesters_used: tuple[str, ...]
    per_harness_counts: dict[str, int]
    total_files_scanned: int
    matching_sessions: int
    skipped_other_repo_sessions: int
    total_redactions_applied: int
    truncated_bytes: int = 0

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "total_prompts": len(self.prompts),
            "harvesters_used": list(self.harvesters_used),
            "per_harness_counts": dict(self.per_harness_counts),
            "total_files_scanned": self.total_files_scanned,
            "matching_sessions": self.matching_sessions,
            "skipped_other_repo_sessions": self.skipped_other_repo_sessions,
            "total_redactions_applied": self.total_redactions_applied,
            "truncated_bytes": self.truncated_bytes,
        }


_LOCK = threading.Lock()
_SCAN_STATE = threading.local()
_REGISTRY: dict[str, HarvesterSpec] = {}
_ALIAS_MAP: dict[str, str] = {}
_DISCOVERED_DEFAULT = False
_DISCOVERY_ERRORS: list[dict[str, str]] = []

_BUILTIN_HARVESTER_LOADERS: dict[str, Callable[[], Any]] = {
    "antigravity": lambda: importlib.import_module("fractalpus.intent_archaeology.harvesters.antigravity"),
    "claude_code": lambda: importlib.import_module("fractalpus.intent_archaeology.harvesters.claude_code"),
    "codex_cli": lambda: importlib.import_module("fractalpus.intent_archaeology.harvesters.codex_cli"),
}

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SYS_MSG_TAG_NAME = "SYSTEM_MESSAGE"
_AUTOMATED_BOILERPLATE_PREFIXES: tuple[str, ...] = (
    "[SHIFT_HANDOFF",
    "[HANDOFF_ACK]",
    "[HEARTBEAT_SUPERVISOR",
    "[SHIFT_ROTATION_TRIGGER]",
    "<" + _SYS_MSG_TAG_NAME + ">",
    "[PR_READY]",
    "[BOOTSTRAP-TO-OFFICIAL-L0]",
)
_BARE_CONTROL_COMMANDS: frozenset[str] = frozenset({
    "/swarm",
    "/compact",
    "/clear",
    "/exit",
    "/quit",
    "/status",
})


def canonicalize_repo_path(raw: str | Path) -> str:
    """Normalize a local filesystem path for cross-OS canonical repo comparison."""
    text = str(raw or "").strip().strip("\"'")
    if not text:
        return ""

    # Handle MSYS/Git-Bash /d/foo style paths on Windows
    if os.name == "nt" and len(text) >= 3 and text[0] == "/" and text[2] == "/" and text[1].isalpha():
        text = f"{text[1].upper()}:/{text[3:]}"

    p = Path(text).expanduser()
    try:
        resolved = p.resolve() if p.exists() else Path(os.path.abspath(str(p)))
    except OSError:
        resolved = p

    norm = str(resolved).replace("\\", "/").rstrip("/")
    if os.name == "nt" or _WIN_DRIVE_RE.match(norm):
        norm = norm.lower()
    return norm


def path_belongs_to_repo(candidate: str | Path | None, repo_root: str | Path) -> bool:
    """Return True iff ``candidate`` is ``repo_root`` or a strict subdirectory of it.

    Prevents sibling prefix collisions (e.g., ``/work/app-2`` will NEVER match ``/work/app``).
    """
    if not candidate:
        return False
    cand_norm = canonicalize_repo_path(candidate)
    root_norm = canonicalize_repo_path(repo_root)
    if not cand_norm or not root_norm:
        return False
    if cand_norm == root_norm:
        return True
    return cand_norm.startswith(root_norm + "/")


def normalize_timestamp_utc(raw: Any, fallback_mtime: float | None = None) -> str:
    """Normalize ISO-8601 string or epoch seconds/ms into canonical UTC ISO-8601."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 1e12:  # epoch milliseconds
            ts /= 1000.0
        if ts > 0:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif isinstance(raw, str) and raw.strip():
        cleaned = raw.strip()
        try:
            iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    if fallback_mtime is not None and fallback_mtime > 0:
        return datetime.fromtimestamp(fallback_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return "1970-01-01T00:00:00Z"


def is_automated_or_boilerplate_prompt(text: str) -> bool:
    """Return True for automated shift-handoff / supervisor / bare control messages."""
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.lower() in _BARE_CONTROL_COMMANDS:
        return True
    upper = stripped.upper()
    for prefix in _AUTOMATED_BOILERPLATE_PREFIXES:
        if upper.startswith(prefix.upper()):
            return True
    return False


def make_prompt_id(source_harness: str, session_id: str, timestamp_utc: str, text: str) -> str:
    """Compute deterministic stable prompt_id for deduplication across rescans."""
    normalized_text = " ".join(text.split())
    digest = hashlib.sha256(
        f"{source_harness}|{session_id}|{timestamp_utc}|{normalized_text}".encode()
    ).hexdigest()[:16]
    return f"{source_harness}:{digest}"


def _store_spec(
    spec: HarvesterSpec,
    target_reg: dict[str, HarvesterSpec],
    target_aliases: dict[str, str],
) -> None:
    target_reg[spec.name] = spec
    target_aliases[spec.name.lower()] = spec.name
    for alias in spec.aliases:
        cleaned = str(alias).strip().lower()
        if cleaned:
            target_aliases[cleaned] = spec.name


def register_harvester(
    name: str,
    *,
    description: str = "",
    aliases: Sequence[str] = (),
    priority: int = 100,
) -> Callable[[Callable[..., HarvesterScanResult]], Callable[..., HarvesterScanResult]]:
    """Decorator registering a drop-in local prompt harvester cell."""

    def _decorator(fn: Callable[..., HarvesterScanResult]) -> Callable[..., HarvesterScanResult]:
        spec = HarvesterSpec(
            name=name,
            description=description or (fn.__doc__ or "").strip().splitlines()[0] if (description or fn.__doc__) else "",
            harvest_fn=fn,
            aliases=tuple(aliases),
            priority=priority,
        )
        fn.__harvester_spec__ = spec
        staged_reg = getattr(_SCAN_STATE, "target_reg", None)
        staged_aliases = getattr(_SCAN_STATE, "target_aliases", None)
        if staged_reg is not None and staged_aliases is not None:
            _store_spec(spec, staged_reg, staged_aliases)
        else:
            with _LOCK:
                _store_spec(spec, _REGISTRY, _ALIAS_MAP)
        return fn

    return _decorator


def _collect_module_specs(
    mod: Any,
    target_reg: dict[str, HarvesterSpec],
    target_aliases: dict[str, str],
) -> None:
    mod_name = getattr(mod, "__name__", None)
    for obj in vars(mod).values():
        attached = getattr(obj, "__harvester_spec__", None)
        if isinstance(attached, HarvesterSpec) and (
            mod_name is None or getattr(obj, "__module__", None) == mod_name
        ):
            _store_spec(attached, target_reg, target_aliases)
    raw_spec = getattr(mod, "HARVESTER_SPEC", None)
    if isinstance(raw_spec, HarvesterSpec):
        _store_spec(raw_spec, target_reg, target_aliases)


def discover_harvesters(
    package_dir: str | Path | None = None,
    *,
    reload: bool = False,
    strict: bool = False,
) -> dict[str, HarvesterSpec]:
    """Dynamically discover all drop-in harvester cells in ``package_dir``."""
    global _DISCOVERED_DEFAULT

    is_default = package_dir is None
    scan_dir = Path(__file__).resolve().parent if is_default else Path(package_dir).resolve()

    if is_default and not reload:
        with _LOCK:
            if _DISCOVERED_DEFAULT:
                return dict(_REGISTRY)

    if not scan_dir.is_dir():
        return {}

    py_files = sorted(
        p for p in scan_dir.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )

    staged_reg: dict[str, HarvesterSpec] = {}
    staged_aliases: dict[str, str] = {}
    staged_errors: list[dict[str, str]] = []

    prev_reg = getattr(_SCAN_STATE, "target_reg", None)
    prev_aliases = getattr(_SCAN_STATE, "target_aliases", None)
    _SCAN_STATE.target_reg = staged_reg
    _SCAN_STATE.target_aliases = staged_aliases
    try:
        for py_file in py_files:
            stem = py_file.stem
            if is_default:
                full_name = f"{__name__}.{stem}"
                try:
                    if stem in _BUILTIN_HARVESTER_LOADERS:
                        mod = _BUILTIN_HARVESTER_LOADERS[stem]()
                    else:
                        mod = importlib.import_module(full_name)
                    if reload:
                        mod = importlib.reload(mod)
                except Exception as exc:
                    staged_errors.append({"module": full_name, "error": f"{type(exc).__name__}: {exc}"})
                    warnings.warn(f"Failed to load harvester cell {full_name}: {exc}", RuntimeWarning, stacklevel=2)
                    if strict:
                        raise
                    continue
            else:
                temp_name = f"_fractalpus_harvester_cell_{stem}_{uuid.uuid4().hex[:8]}"
                try:
                    spec_obj = importlib.util.spec_from_file_location(temp_name, py_file)
                    if spec_obj is None or spec_obj.loader is None:
                        raise ImportError(f"Could not load harvester cell {py_file}")
                    mod = importlib.util.module_from_spec(spec_obj)
                    if temp_name not in sys.modules:
                        sys.modules[temp_name] = mod
                    try:
                        spec_obj.loader.exec_module(mod)
                    finally:
                        if sys.modules.get(temp_name) is mod:
                            sys.modules.pop(temp_name, None)
                except Exception as exc:
                    staged_errors.append({"module": temp_name, "error": f"{type(exc).__name__}: {exc}"})
                    warnings.warn(f"Failed to load harvester cell {py_file}: {exc}", RuntimeWarning, stacklevel=2)
                    if strict:
                        raise
                    continue

            _collect_module_specs(mod, staged_reg, staged_aliases)
    finally:
        _SCAN_STATE.target_reg = prev_reg
        _SCAN_STATE.target_aliases = prev_aliases

    if is_default:
        with _LOCK:
            if reload:
                _REGISTRY.clear()
                _ALIAS_MAP.clear()
                _DISCOVERY_ERRORS[:] = staged_errors
            else:
                _DISCOVERY_ERRORS.extend(staged_errors)
            _REGISTRY.update(staged_reg)
            _ALIAS_MAP.update(staged_aliases)
            _DISCOVERED_DEFAULT = True
            return dict(_REGISTRY)

    return dict(staged_reg)


def _resolve_requested_harvesters(
    sources: Sequence[str] | str,
    registry: Mapping[str, HarvesterSpec],
) -> list[HarvesterSpec]:
    if isinstance(sources, str):
        raw_items = [tok.strip() for tok in sources.split(",") if tok.strip()]
    else:
        raw_items = []
        for item in sources:
            for tok in str(item).split(","):
                cleaned = tok.strip()
                if cleaned:
                    raw_items.append(cleaned)

    ordered = sorted(registry.values(), key=lambda s: (s.priority, s.name))
    if not raw_items or any(tok.lower() == "auto" for tok in raw_items):
        return ordered

    alias_lookup: dict[str, HarvesterSpec] = {}
    for spec in ordered:
        alias_lookup[spec.name.lower()] = spec
        for alias in spec.aliases:
            alias_lookup[alias.lower()] = spec

    selected: list[HarvesterSpec] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for tok in raw_items:
        spec = alias_lookup.get(tok.lower())
        if spec is None:
            unknown.append(tok)
            continue
        if spec.name not in seen:
            selected.append(spec)
            seen.add(spec.name)

    if unknown:
        available = ", ".join(s.name for s in ordered)
        raise ValueError(f"Unknown harvester source(s): {', '.join(unknown)}. Available: {available}")
    return selected


def _resolve_roots_for_harvester(
    spec: HarvesterSpec,
    extra_roots: Mapping[str, Any] | None,
) -> list[Path] | None:
    if not extra_roots:
        return None
    candidates = [spec.name, *spec.aliases]
    for key in candidates:
        for map_key, val in extra_roots.items():
            if map_key.lower() == key.lower() and val is not None:
                if isinstance(val, (str, Path)):
                    return [Path(val)]
                if isinstance(val, Sequence):
                    return [Path(v) for v in val if v]
    return None


def harvest_repo_prompts(
    repo_root: str | Path,
    *,
    sources: Sequence[str] | str = ("auto",),
    extra_roots: Mapping[str, Any] | None = None,
    scrub: bool = True,
    harvesters_dir: str | Path | None = None,
    since_mtime: float | None = None,
    max_scan_seconds: float | None = None,
    newest_first: bool = False,
) -> HarvestResult:
    """Harvest, scrub, deduplicate, and chronologically sort repo-scoped human prompts.

    Strictly scoped to ``repo_root`` — never pulls prompts from unrelated repositories.
    """
    resolved_root = Path(repo_root).resolve()
    registry = discover_harvesters(package_dir=harvesters_dir)
    selected = _resolve_requested_harvesters(sources, registry)
    deadline = (
        time.monotonic() + max(0.0, float(max_scan_seconds))
        if max_scan_seconds is not None
        else None
    )

    all_prompts: list[HarvestedPromptV1] = []
    per_harness_counts: dict[str, int] = {}
    total_files = 0
    total_matching = 0
    total_skipped = 0
    total_redactions = 0

    for spec in selected:
        if deadline is not None and time.monotonic() >= deadline:
            break
        roots = _resolve_roots_for_harvester(spec, extra_roots)
        call_kwargs: dict[str, Any] = {"roots": roots}
        try:
            sig = inspect.signature(spec.harvest_fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            params = {}
            accepts_var_kw = False
        if since_mtime is not None and (accepts_var_kw or "since_mtime" in params):
            call_kwargs["since_mtime"] = since_mtime
        if deadline is not None and (accepts_var_kw or "max_scan_seconds" in params):
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0.0:
                break
            call_kwargs["max_scan_seconds"] = remaining
        if newest_first and (accepts_var_kw or "newest_first" in params):
            call_kwargs["newest_first"] = newest_first
        scan_result = spec.harvest_fn(resolved_root, **call_kwargs)
        total_files += int(scan_result.files_scanned)
        total_matching += int(scan_result.matching_sessions)
        total_skipped += int(scan_result.skipped_other_repo_sessions)

        kept_for_harness = 0
        for rec in scan_result.prompts:
            text = rec.text
            redactions = int(rec.redactions_applied)
            if scrub:
                scrubbed_text, added = scrub_secrets_and_paths(text)
                text = scrubbed_text
                redactions += added
            source_file_clean = rec.source_file
            if scrub and source_file_clean:
                source_file_clean, _ = scrub_secrets_and_paths(source_file_clean)
            repo_clean = resolved_root.as_posix()
            if scrub:
                repo_clean, _ = scrub_secrets_and_paths(repo_clean)

            if is_automated_or_boilerplate_prompt(text):
                continue

            pid = make_prompt_id(rec.source_harness, rec.session_id, rec.timestamp_utc, text)
            all_prompts.append(
                HarvestedPromptV1(
                    prompt_id=pid,
                    source_harness=rec.source_harness,
                    session_id=rec.session_id,
                    timestamp_utc=rec.timestamp_utc,
                    text=text,
                    char_len=len(text),
                    redactions_applied=redactions,
                    repo_root=repo_clean,
                    source_file=source_file_clean,
                )
            )
            total_redactions += redactions
            kept_for_harness += 1

        per_harness_counts[spec.name] = kept_for_harness

    # Deduplicate by prompt_id while also guarding duplicate normalized text within same session+ts
    deduped: list[HarvestedPromptV1] = []
    seen_ids: set[str] = set()
    for p in sorted(
        all_prompts,
        key=lambda r: (r.timestamp_utc, r.source_harness, r.session_id, r.prompt_id),
    ):
        if p.prompt_id in seen_ids:
            continue
        seen_ids.add(p.prompt_id)
        deduped.append(p)

    # Recompute exact post-dedup per-harness counts
    final_counts: dict[str, int] = {spec.name: 0 for spec in selected}
    for p in deduped:
        final_counts[p.source_harness] = final_counts.get(p.source_harness, 0) + 1

    return HarvestResult(
        repo_root=resolved_root.as_posix(),
        prompts=tuple(deduped),
        harvesters_used=tuple(spec.name for spec in selected),
        per_harness_counts=final_counts,
        total_files_scanned=total_files,
        matching_sessions=total_matching,
        skipped_other_repo_sessions=total_skipped,
        total_redactions_applied=total_redactions,
        truncated_bytes=0,
    )


DETECT_CACHE_FILENAME = "detect_cache.json"
DIR_INDEX_FILENAME = "intent_archaeology_dir_index.json"
DIR_INDEX_SCHEMA_VERSION = "IntentArchaeologyDirIndexV1"
NEGATIVE_CACHE_TTL_S = 30.0
CODEX_BUDGET_RESERVE_FRACTION = 0.25
_JSON_PATH_FIELD_RE = re.compile(
    r'"(?:cwd|projectPath|project_path|workspace|workspace_root|repo_root|working_directory)"\s*:\s*"((?:\\.|[^"\\])+)"'
)
_PATH_TOKEN_RE = re.compile(r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\r\n\"'<>`]+|/(?:[^\s\"'<>`]+))")
_JSON_RAW_ESC_RE = re.compile(r'\\([\\nrt/"])')


def _decode_json_path_prefix(raw: str) -> str:
    """Decode a raw JSON-escaped path prefix, stopping at the first JSON newline/tab escape."""
    out: list[str] = []
    pos = 0
    for m in _JSON_RAW_ESC_RE.finditer(raw):
        out.append(raw[pos:m.start()])
        ch = m.group(1)
        if ch in ("n", "r", "t"):
            pos = len(raw)
            break
        out.append(ch)
        pos = m.end()
    else:
        out.append(raw[pos:])
    return "".join(out).strip().strip("\"'`").rstrip(".,;:`)}\"'")


@dataclass(frozen=True)
class UnminedIntentTriggerV1:
    """Fast (<20ms) autonomic SessionStart/Day-0 brownfield intent trigger signal."""

    repo_root: str
    should_trigger: bool
    already_mined: bool
    last_mined_utc: str | None
    harnesses_detected: tuple[str, ...]
    unmined_sessions_detected: int
    elapsed_ms: float
    time_budget_ms: float
    budget_exhausted: bool
    recommended_action: str
    recommended_command: str
    session_start_hint: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "UnminedIntentTriggerV1",
            "repo_root": self.repo_root,
            "should_trigger": self.should_trigger,
            "already_mined": self.already_mined,
            "last_mined_utc": self.last_mined_utc,
            "harnesses_detected": list(self.harnesses_detected),
            "unmined_sessions_detected": self.unmined_sessions_detected,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "time_budget_ms": round(self.time_budget_ms, 3),
            "budget_exhausted": self.budget_exhausted,
            "recommended_action": self.recommended_action,
            "recommended_command": self.recommended_command,
            "session_start_hint": self.session_start_hint,
            "cache_hit": self.cache_hit,
        }


def _read_head_text(path: Path, max_bytes: int = 16384) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(max_bytes)
        return raw.decode("utf-8-sig", errors="replace")
    except OSError:
        return ""


def _read_tail_text(path: Path, max_bytes: int = 16384) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
        return raw.decode("utf-8-sig", errors="replace")
    except OSError:
        return ""


def _unescape_json_path_candidate(raw: str) -> str:
    cleaned = raw.strip().strip("\"'`")
    if "\\\\" in cleaned or "\\/" in cleaned:
        while "\\\\" in cleaned:
            cleaned = cleaned.replace("\\\\", "\\")
        cleaned = cleaned.replace("\\/", "/")
    return cleaned.rstrip(".,;:`)}\"'")


def _extra_roots_cache_key(effective_roots: Mapping[str, Sequence[Path]]) -> str:
    norm_items: list[tuple[str, str]] = []
    for k, paths in sorted(effective_roots.items(), key=lambda kv: str(kv[0]).lower()):
        norm_items.append((str(k).lower(), "|".join(canonicalize_repo_path(x) for x in paths if x)))
    raw = json.dumps(norm_items, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _read_detect_cache(
    cache_path: Path,
    *,
    canon_root: str,
    last_mined_mtime: float,
    extra_roots_key: str,
    cache_ttl_s: float,
    time_budget_ms: float,
    t0: float,
) -> UnminedIntentTriggerV1 | None:
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != "UnminedIntentTriggerV1":
        return None
    if canonicalize_repo_path(str(data.get("repo_root") or "")) != canon_root:
        return None
    if str(data.get("extra_roots_key") or "") != extra_roots_key:
        return None
    try:
        cached_at = float(data.get("cached_at_epoch"))
        cached_mined_mtime = float(data.get("last_mined_mtime"))
        unmined_sessions = int(data.get("unmined_sessions_detected"))
    except (TypeError, ValueError):
        return None
    should_trigger = bool(data.get("should_trigger")) and unmined_sessions > 0
    was_exhausted = bool(data.get("budget_exhausted"))
    if was_exhausted:
        raw_cached_budget = data.get("time_budget_ms")
        try:
            cached_budget_ms = float(raw_cached_budget) if raw_cached_budget is not None else 0.0
        except (TypeError, ValueError):
            cached_budget_ms = 0.0
        if float(time_budget_ms) > cached_budget_ms:
            return None
    effective_ttl_s = (
        float(cache_ttl_s)
        if (should_trigger and not was_exhausted)
        else min(float(cache_ttl_s), NEGATIVE_CACHE_TTL_S)
    )
    age_s = time.time() - cached_at
    if age_s < 0.0 or age_s > effective_ttl_s:
        return None
    if abs(cached_mined_mtime - last_mined_mtime) > 1e-6:
        return None
    raw_harnesses = data.get("harnesses_detected")
    if not isinstance(raw_harnesses, list) or not all(isinstance(h, str) and h for h in raw_harnesses):
        return None
    harnesses = tuple(raw_harnesses)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget_exhausted = was_exhausted or (elapsed_ms >= float(time_budget_ms))
    return UnminedIntentTriggerV1(
        repo_root=str(data.get("repo_root") or canon_root),
        should_trigger=should_trigger,
        already_mined=bool(data.get("already_mined")),
        last_mined_utc=str(data["last_mined_utc"]) if isinstance(data.get("last_mined_utc"), str) and data.get("last_mined_utc") else None,
        harnesses_detected=harnesses,
        unmined_sessions_detected=unmined_sessions,
        elapsed_ms=elapsed_ms,
        time_budget_ms=float(time_budget_ms),
        budget_exhausted=budget_exhausted,
        recommended_action=str(data.get("recommended_action") or ("run_recover_intent" if should_trigger else "no_history_detected")),
        recommended_command=str(data.get("recommended_command") or "fractalpus recover-intent run --repo-root . --json"),
        session_start_hint=str(data.get("session_start_hint") or ""),
        cache_hit=True,
    )


def _load_dir_index(index_path: Path) -> dict[str, dict[str, Any]]:
    if not index_path.is_file():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema_version") != DIR_INDEX_SCHEMA_VERSION:
        return {}
    roots = data.get("roots")
    if not isinstance(roots, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for k, v in roots.items():
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("dirs"), list):
            clean[k] = v
    return clean


def _save_dir_index(index_path: Path, roots: Mapping[str, Mapping[str, Any]]) -> None:
    payload = {
        "schema_version": DIR_INDEX_SCHEMA_VERSION,
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "roots": dict(roots),
    }
    tmp_path: Path | None = None
    try:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".dir_index.", suffix=".tmp", dir=str(index_path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(str(tmp_path), str(index_path))
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _write_detect_cache(
    cache_path: Path,
    trigger: UnminedIntentTriggerV1,
    *,
    last_mined_mtime: float,
    extra_roots_key: str,
) -> None:
    payload = {
        **trigger.to_dict(),
        "time_budget_ms": float(trigger.time_budget_ms),
        "cache_hit": False,
        "cached_at_epoch": time.time(),
        "last_mined_mtime": last_mined_mtime,
        "extra_roots_key": extra_roots_key,
    }
    tmp_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".detect_cache.", suffix=".tmp", dir=str(cache_path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(str(tmp_path), str(cache_path))
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _fast_path_belongs_to_canon(candidate: str, canon_root: str) -> bool:
    if not candidate or not canon_root:
        return False
    cand = candidate.strip().strip("\"'")
    if os.name == "nt" and len(cand) >= 3 and cand[0] == "/" and cand[2] == "/" and cand[1].isalpha():
        cand = f"{cand[1].upper()}:/{cand[3:]}"
    norm = cand.replace("\\", "/").rstrip("/")
    if os.name == "nt" or _WIN_DRIVE_RE.match(norm):
        norm = norm.lower()
    if norm == canon_root or norm.startswith(canon_root + "/"):
        return True
    # Fallback to full canonicalization only if relative/symlink normalization needed
    return path_belongs_to_repo(cand, canon_root)


def _text_mentions_repo(
    text: str,
    canon_root: str,
    repo_name_lower: str,
    *,
    authoritative_only: bool = False,
) -> bool:
    if not text:
        return False
    if repo_name_lower and repo_name_lower not in text.lower():
        return False
    # Parse JSON lines / metadata fields quickly to confirm exact repo ownership (zero sibling collisions!)
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                candidates: list[Any] = [
                    obj.get("cwd"),
                    obj.get("projectPath"),
                    obj.get("workspace"),
                    obj.get("workspace_root"),
                    obj.get("repo_root"),
                ]
                payload = obj.get("payload")
                if isinstance(payload, dict):
                    candidates.extend([
                        payload.get("cwd"),
                        payload.get("workspace"),
                        payload.get("workspace_root"),
                        payload.get("repo_root"),
                    ])
                meta = obj.get("metadata")
                if isinstance(meta, dict):
                    candidates.extend([meta.get("cwd"), meta.get("workspace_root"), meta.get("repo_root")])
                for cand in candidates:
                    if isinstance(cand, str) and _fast_path_belongs_to_canon(cand, canon_root):
                        return True
                if authoritative_only:
                    continue
                content = obj.get("content")
                if isinstance(content, str) and repo_name_lower in content.lower():
                    for tok in _PATH_TOKEN_RE.findall(content):
                        if _fast_path_belongs_to_canon(_unescape_json_path_candidate(tok), canon_root):
                            return True
            else:
                # Truncated JSON line (common for real Antigravity/Codex head reads):
                # extract structured JSON path fields first.
                found_authoritative_field = False
                for m in _JSON_PATH_FIELD_RE.finditer(stripped):
                    found_authoritative_field = True
                    raw_val = m.group(1)
                    try:
                        decoded = json.loads(f'"{raw_val}"')
                    except ValueError:
                        decoded = _unescape_json_path_candidate(raw_val)
                    if isinstance(decoded, str) and _fast_path_belongs_to_canon(decoded, canon_root):
                        return True
                if authoritative_only or found_authoritative_field:
                    continue
                if not repo_name_lower or repo_name_lower in stripped.lower():
                    for tok in _PATH_TOKEN_RE.findall(stripped):
                        cand = _decode_json_path_prefix(tok)
                        if _fast_path_belongs_to_canon(cand, canon_root):
                            return True
                        # Handle double-encoded JSON strings (e.g. tool output embedding JSONL)
                        unesc = _unescape_json_path_candidate(tok)
                        if unesc != cand and _fast_path_belongs_to_canon(unesc, canon_root):
                            return True
        elif not authoritative_only:
            for tok in _PATH_TOKEN_RE.findall(stripped):
                if _fast_path_belongs_to_canon(_unescape_json_path_candidate(tok), canon_root):
                    return True
    return False


def detect_unmined_repo_intent(
    repo_root: str | Path,
    *,
    extra_roots: Mapping[str, Any] | None = None,
    time_budget_ms: float = 20.0,
    hook_mode: bool = False,
    use_cache: bool = True,
    write_cache: bool = False,
    cache_ttl_s: float = 300.0,
) -> UnminedIntentTriggerV1:
    """Fast, read-only autonomic SessionStart/Day-0 detector for unmined repo prompt history.

    Probes Antigravity, Claude Code, and Codex CLI session stores strictly scoped
    to ``repo_root`` within ``time_budget_ms`` without mutating ``.ops/`` or git
    unless ``write_cache=True``.
    """
    t0 = time.perf_counter()
    budget_s = max(0.001, float(time_budget_ms) / 1000.0)
    abs_deadline = t0 + budget_s
    budget_exhausted = False

    resolved_root = Path(repo_root).resolve()
    canon_root = canonicalize_repo_path(resolved_root)
    repo_name_lower = resolved_root.name.lower()

    # Check whether this repo has already been mined
    airgap_dir = resolved_root / AIRGAP_REL_DIR
    corpus_file = airgap_dir / CORPUS_FILENAME
    audit_file = airgap_dir / "audit_report.json"
    cache_file = airgap_dir / DETECT_CACHE_FILENAME
    dir_index_file = resolved_root / ".ops" / DIR_INDEX_FILENAME
    codex_reserve_s = budget_s * CODEX_BUDGET_RESERVE_FRACTION
    last_mined_mtime = 0.0
    for marker in (corpus_file, audit_file):
        try:
            if marker.is_file():
                last_mined_mtime = max(last_mined_mtime, marker.stat().st_mtime)
        except OSError:
            pass
    already_mined = last_mined_mtime > 0.0
    last_mined_utc = normalize_timestamp_utc(last_mined_mtime) if already_mined else None

    def _resolve_root_list(keys: Sequence[str], default_path: Path) -> list[Path]:
        if extra_roots:
            for k in keys:
                for ek, ev in extra_roots.items():
                    if ek.lower() == k.lower() and ev is not None:
                        if isinstance(ev, (str, Path)):
                            return [Path(ev).expanduser()]
                        if isinstance(ev, Sequence):
                            return [Path(x).expanduser() for x in ev if x]
        return [default_path]

    claude_default = Path(os.environ["CLAUDE_PROJECTS_ROOT"]).expanduser() if os.environ.get("CLAUDE_PROJECTS_ROOT", "").strip() else (Path.home() / ".claude" / "projects")
    claude_roots = _resolve_root_list(("claude_code", "claude", "claude-code"), claude_default)
    codex_default = Path(os.environ["CODEX_HOME"]).expanduser() if os.environ.get("CODEX_HOME", "").strip() else (Path.home() / ".codex")
    codex_roots = _resolve_root_list(("codex_cli", "codex", "codex-cli"), codex_default)
    ag_default = Path(os.environ["ANTIGRAVITY_BRAIN_ROOT"]).expanduser() if os.environ.get("ANTIGRAVITY_BRAIN_ROOT", "").strip() else (Path.home() / ".gemini" / "antigravity" / "brain")
    ag_roots = _resolve_root_list(("antigravity", "ag"), ag_default)
    extra_roots_key = _extra_roots_cache_key({
        "claude_code": claude_roots,
        "codex_cli": codex_roots,
        "antigravity": ag_roots,
    })

    if use_cache:
        cached = _read_detect_cache(
            cache_file,
            canon_root=canon_root,
            last_mined_mtime=last_mined_mtime,
            extra_roots_key=extra_roots_key,
            cache_ttl_s=cache_ttl_s,
            time_budget_ms=float(time_budget_ms),
            t0=t0,
        )
        if cached is not None:
            return cached

    harnesses_detected: list[str] = []
    unmined_sessions = 0

    def _run_claude_probe() -> tuple[str, int, bool, bool]:
        local_incomplete = False
        local_exhausted = False
        expected_slug = re.sub(r"[^A-Za-z0-9]+", "-", str(resolved_root).replace("\\", "/")).strip("-").lower()
        hits = 0
        for croot in claude_roots:
            if time.perf_counter() >= abs_deadline:
                local_exhausted = True
                local_incomplete = True
                break
            if not croot.is_dir():
                continue
            try:
                with os.scandir(croot) as it:
                    for entry in it:
                        if time.perf_counter() >= abs_deadline:
                            local_exhausted = True
                            local_incomplete = True
                            break
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        norm_dir = re.sub(r"[^a-z0-9]+", "-", entry.name.lower()).strip("-")
                        if norm_dir != expected_slug:
                            continue
                        with os.scandir(entry.path) as sit:
                            for jf in sit:
                                if time.perf_counter() >= abs_deadline:
                                    local_exhausted = True
                                    local_incomplete = True
                                    break
                                if not jf.name.endswith(".jsonl") or not jf.is_file(follow_symlinks=False):
                                    continue
                                try:
                                    if jf.stat(follow_symlinks=False).st_mtime <= last_mined_mtime:
                                        continue
                                except OSError:
                                    continue
                                head = _read_head_text(Path(jf.path), max_bytes=16384)
                                if _text_mentions_repo(head, canon_root, repo_name_lower):
                                    hits += 1
                                    break
                        if hits > 0:
                            break
            except OSError:
                continue
            if hits > 0:
                break
        return ("claude_code", hits, local_incomplete, local_exhausted)

    def _run_codex_probe() -> tuple[str, int, bool, bool]:
        local_incomplete = False
        local_exhausted = False
        hits = 0
        for xroot in codex_roots:
            if time.perf_counter() >= abs_deadline:
                local_exhausted = True
                local_incomplete = True
                break
            if not xroot.is_dir():
                continue
            hist = xroot / "history.jsonl"
            try:
                if hist.is_file() and hist.stat().st_mtime > last_mined_mtime:
                    tail = _read_tail_text(hist, max_bytes=16384)
                    if _text_mentions_repo(tail, canon_root, repo_name_lower, authoritative_only=True):
                        hits += 1
            except OSError:
                pass
            if hits == 0 and time.perf_counter() < abs_deadline:
                sess_dir = xroot / "sessions"
                if sess_dir.is_dir():
                    stack = [sess_dir]
                    while stack and hits == 0:
                        if time.perf_counter() >= abs_deadline:
                            local_exhausted = True
                            local_incomplete = True
                            break
                        cur = stack.pop()
                        try:
                            with os.scandir(cur) as it:
                                entries = sorted(it, key=lambda e: e.name, reverse=True)
                        except OSError:
                            continue
                        for entry in entries:
                            if time.perf_counter() >= abs_deadline:
                                local_exhausted = True
                                local_incomplete = True
                                break
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                                try:
                                    if entry.stat(follow_symlinks=False).st_mtime <= last_mined_mtime:
                                        continue
                                except OSError:
                                    continue
                                head = _read_head_text(Path(entry.path), max_bytes=16384)
                                if _text_mentions_repo(head, canon_root, repo_name_lower, authoritative_only=True):
                                    hits += 1
                                    break
            if hits > 0:
                break
        return ("codex_cli", hits, local_incomplete, local_exhausted)

    def _run_antigravity_probe(ag_deadline: float) -> tuple[str, int, bool, bool]:
        local_incomplete = False
        local_exhausted = False
        hits = 0
        dir_index = _load_dir_index(dir_index_file) if use_cache or write_cache else {}
        dir_index_dirty = False
        for aroot in ag_roots:
            if time.perf_counter() >= ag_deadline:
                local_exhausted = True
                local_incomplete = True
                break
            if not aroot.is_dir():
                continue
            try:
                root_mtime = float(aroot.stat().st_mtime)
            except OSError:
                continue
            root_key = canonicalize_repo_path(aroot)
            cached_root = dir_index.get(root_key)
            dirs: list[tuple[float, str]] | None = None
            if (
                use_cache
                and cached_root is not None
                and isinstance(cached_root.get("root_mtime"), (int, float))
                and abs(float(cached_root["root_mtime"]) - root_mtime) <= 1e-6
            ):
                dirs = [
                    (float(item[0]), str(item[1]))
                    for item in cached_root["dirs"]
                    if isinstance(item, (list, tuple)) and len(item) == 2
                ]
            if dirs is None:
                try:
                    with os.scandir(aroot) as it:
                        dirs = []
                        root_scan_exhausted = False
                        for idx, e in enumerate(it):
                            if (idx & 255) == 0 and time.perf_counter() >= ag_deadline:
                                local_exhausted = True
                                local_incomplete = True
                                root_scan_exhausted = True
                                break
                            if e.is_dir(follow_symlinks=False):
                                logs_dir = Path(e.path) / ".system_generated" / "logs"
                                tfile = logs_dir / "transcript_full.jsonl"
                                if not tfile.is_file():
                                    tfile = logs_dir / "transcript.jsonl"
                                if not tfile.is_file():
                                    continue
                                try:
                                    dirs.append((tfile.stat().st_mtime, str(tfile)))
                                except OSError:
                                    continue
                    dirs.sort(key=lambda item: item[0], reverse=True)
                    if write_cache and not root_scan_exhausted:
                        dir_index[root_key] = {
                            "root_mtime": root_mtime,
                            "dirs": [[m, p] for m, p in dirs],
                        }
                        dir_index_dirty = True
                except OSError:
                    continue
            for _mtime, tpath in dirs:
                if time.perf_counter() >= ag_deadline:
                    local_exhausted = True
                    local_incomplete = True
                    break
                tfile = Path(tpath)
                if not tfile.is_file():
                    continue
                try:
                    if tfile.stat().st_mtime <= last_mined_mtime:
                        continue
                except OSError:
                    continue
                head = _read_head_text(tfile, max_bytes=16384)
                if _text_mentions_repo(head, canon_root, repo_name_lower):
                    hits += 1
                    break
            if hits > 0:
                break
        if write_cache and dir_index_dirty:
            _save_dir_index(dir_index_file, dir_index)
        return ("antigravity", hits, local_incomplete, local_exhausted)

    # Run sequentially to avoid Windows NTFS contention and hanging thread joins:
    # 1. Claude Code (O(1) slug lookup, ~5-10ms)
    # 2. Antigravity (warm O(1) dir-mtime index + newest-first head sniff; reserves 25% for Codex)
    # 3. Codex CLI (history tail + newest-first session head sniff within its reserved 25% slice)
    claude_res = _run_claude_probe()
    ag_deadline = max(time.perf_counter(), abs_deadline - codex_reserve_s)
    ag_res = _run_antigravity_probe(ag_deadline)
    codex_res = _run_codex_probe()
    probe_results = [claude_res, ag_res, codex_res]

    for harness_name, hits, _local_inc, local_exh in probe_results:
        if hits > 0:
            harnesses_detected.append(harness_name)
            unmined_sessions += hits
        if local_exh:
            budget_exhausted = True

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms >= float(time_budget_ms):
        budget_exhausted = True
    should_trigger = unmined_sessions > 0
    if should_trigger:
        action = "run_recover_intent"
        harnesses_str = ", ".join(harnesses_detected)
        hint = (
            f"[AUTONOMIC] Detected unmined brownfield prompt history for `{resolved_root.name}` "
            f"across {harnesses_str}. Run `fractalpus recover-intent run --repo-root . --json` "
            "to recover dropped/hollowed intent automatically (zero manual slash-command required)."
        )
    elif already_mined:
        action = "already_up_to_date"
        hint = ""
    else:
        action = "no_history_detected"
        hint = ""

    trigger = UnminedIntentTriggerV1(
        repo_root=resolved_root.as_posix(),
        should_trigger=should_trigger,
        already_mined=already_mined,
        last_mined_utc=last_mined_utc,
        harnesses_detected=tuple(harnesses_detected),
        unmined_sessions_detected=unmined_sessions,
        elapsed_ms=elapsed_ms,
        time_budget_ms=float(time_budget_ms),
        budget_exhausted=budget_exhausted,
        recommended_action=action,
        recommended_command="fractalpus recover-intent run --repo-root . --json",
        session_start_hint=hint,
        cache_hit=False,
    )
    # Cache positive complete triggers for cache_ttl_s and partial/negative scans
    # for the shorter NEGATIVE_CACHE_TTL_S so warm SessionStart hooks stay O(1).
    if write_cache:
        _write_detect_cache(
            cache_file,
            trigger,
            last_mined_mtime=last_mined_mtime,
            extra_roots_key=extra_roots_key,
        )
    return trigger


__all__ = [
    "HarvestResult",
    "HarvestedPromptV1",
    "HarvesterScanResult",
    "HarvesterSpec",
    "UnminedIntentTriggerV1",
    "canonicalize_repo_path",
    "detect_unmined_repo_intent",
    "discover_harvesters",
    "harvest_repo_prompts",
    "is_automated_or_boilerplate_prompt",
    "make_prompt_id",
    "normalize_timestamp_utc",
    "path_belongs_to_repo",
    "register_harvester",
]
