"""On-disk SmartScriptStore, atomic JSON writes, and manifest normalization helpers."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.compiler import SmartScriptManifest
from fractalpus.smartscripts.recorder import atomic_append_jsonl

_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_FULL_PLACEHOLDER_RE = re.compile(r"^\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}$")
_INTERNAL_METADATA_STEMS = frozenset(
    {
        "registry",
        "canary_queue",
        "crystallizer_cursor",
        "active_do.pin",
        "composable_registry",
        "pending_pre_invocation_notices",
    }
)
logger = logging.getLogger("fractalpus.smartscripts.store")
_STORE_QUEUE_LOCKS_GUARD = threading.Lock()
_STORE_QUEUE_LOCKS: dict[str, threading.Lock] = {}


def _get_store_queue_lock(store_dir: Path | str) -> threading.Lock:
    """Return a shared store-wide lock keyed by normalized ``store_dir``."""
    try:
        key = os.path.normcase(str(Path(store_dir).resolve()))
    except OSError:
        key = os.path.normcase(os.path.abspath(str(store_dir)))
    with _STORE_QUEUE_LOCKS_GUARD:
        lock = _STORE_QUEUE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STORE_QUEUE_LOCKS[key] = lock
        return lock


def _quarantine_corrupt_file(path: Path, reason: str) -> Path | None:
    """Quarantine a corrupt JSON/queue file instead of silently resetting it."""
    if not path.is_file():
        return None
    stamp = _utc_now_iso().replace(":", "").replace("-", "")
    quarantine_path = path.with_name(
        f"{path.name}.corrupt.{stamp}.{uuid.uuid4().hex[:8]}.quarantine"
    )
    try:
        os.replace(path, quarantine_path)
    except OSError:
        try:
            shutil.copy2(path, quarantine_path)
        except OSError as copy_exc:
            logger.warning(
                "Failed to quarantine corrupt file %s (%s): %s",
                path,
                reason,
                copy_exc,
            )
            return None
    logger.warning(
        "Quarantined corrupt file %s to %s (reason=%s)",
        path,
        quarantine_path,
        reason,
    )
    return quarantine_path


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` via temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Atomically copy ``src`` to ``dst`` via a temp file in the destination directory."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst.parent),
        prefix=f".{dst.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as dst_fh, src.open("rb") as src_fh:
            shutil.copyfileobj(src_fh, dst_fh)
            dst_fh.flush()
            try:
                os.fsync(dst_fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def resolve_primary_repo_root(start_path: Path | str | None = None) -> Path | None:
    """Locate the primary git repository root via pure-stdlib ``.git`` walk (zero subprocesses)."""
    try:
        current = Path(start_path).resolve() if start_path is not None else Path.cwd().resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent

    for directory in (current, *current.parents):
        dot_git = directory / ".git"
        if dot_git.is_dir():
            return directory
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return directory
            gitdir_raw = ""
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_raw = stripped.split(":", 1)[1].strip()
                    break
            if not gitdir_raw:
                return directory
            gitdir_path = Path(gitdir_raw)
            if not gitdir_path.is_absolute():
                gitdir_path = (directory / gitdir_path).resolve()
            else:
                gitdir_path = gitdir_path.resolve()

            commondir_file = gitdir_path / "commondir"
            if commondir_file.is_file():
                try:
                    common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    common_raw = ""
                if common_raw:
                    common_path = Path(common_raw)
                    if not common_path.is_absolute():
                        common_path = (gitdir_path / common_path).resolve()
                    else:
                        common_path = common_path.resolve()
                    if common_path.name == ".git":
                        return common_path.parent
                    return common_path

            if gitdir_path.name == ".git":
                return gitdir_path.parent
            for parent in gitdir_path.parents:
                if parent.name == ".git":
                    return parent.parent
            return gitdir_path.parent
    return None


def resolve_smartscript_store_hierarchy(
    store_dir_or_root: Path | str | None = None,
    *,
    include_depot: bool | None = None,
) -> list[Path]:
    """Return deduplicated SmartScript store directories in precedence order.

    Precedence:
      1. ``<current_worktree>/.ops/smartscripts`` (or explicit store_dir)
      2. ``<primary_repo_root>/.ops/smartscripts`` (if inside a linked worktree)
      3. ``~/.smartscript-depot/packs`` (global depot, for repo stores or when requested)
    """
    if store_dir_or_root is None:
        primary_store = Path.cwd() / ".ops" / "smartscripts"
        search_root = Path.cwd()
        is_repo_store = True
    else:
        p = Path(store_dir_or_root)
        if p.name == "smartscripts" and p.parent.name == ".ops":
            primary_store = p
            search_root = p.parent.parent
            is_repo_store = True
        elif (p / ".ops").is_dir() or (p / ".git").exists():
            primary_store = p / ".ops" / "smartscripts"
            search_root = p
            is_repo_store = True
        else:
            primary_store = p
            search_root = p
            is_repo_store = False

    candidates: list[Path] = [primary_store]
    primary_repo_root: Path | None = None
    if is_repo_store:
        primary_repo_root = resolve_primary_repo_root(search_root)
        if primary_repo_root is not None:
            candidates.append(primary_repo_root / ".ops" / "smartscripts")

    use_depot = (
        include_depot
        if include_depot is not None
        else (is_repo_store and primary_repo_root is not None)
    )
    if use_depot:
        candidates.append(Path.home() / ".smartscript-depot" / "packs")

    deduped: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            key = os.path.normcase(str(cand.resolve()))
        except OSError:
            key = os.path.normcase(os.path.abspath(str(cand)))
        if key not in seen:
            seen.add(key)
            deduped.append(cand)
    return deduped


def _resolve_repo_root(store_dir: Path, repo_root: Path | str | None = None) -> Path:
    """Locate the repository from the store layout, before following store symlinks."""
    if repo_root is not None:
        return Path(repo_root)
    if store_dir.name == "smartscripts" and store_dir.parent.name == ".ops":
        return store_dir.parent.parent.resolve()
    return store_dir.resolve().parent


def _append_rsi_deopt_event(
    store_dir: Path,
    *,
    skill_id: str,
    deopt_code: str,
    failed_assertion: str,
    stderr_excerpt: str,
    falsifying_receipt: str,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Append a structured deopt bailout event to `<repo_root>/.ops/rsi/events.jsonl`."""
    root = _resolve_repo_root(store_dir, repo_root)
    events_path = root / ".ops" / "rsi" / "events.jsonl"
    idempotency_key = hashlib.sha256(
        f"{skill_id}|{deopt_code}|{failed_assertion}|{falsifying_receipt}".encode()
    ).hexdigest()
    payload = {
        "skill_id": skill_id,
        "deopt_code": deopt_code,
        "failed_assertion": failed_assertion,
        "stderr_excerpt": stderr_excerpt[:512],
        "falsifying_receipt": falsifying_receipt,
    }
    try:
        from fractalpus.rsi.events import append_event

        return append_event(
            events_path,
            event="smartscript.deopt_bailout",
            source="fractalpus.smartscripts.runtime",
            payload=payload,
            idempotency_key=idempotency_key,
        )
    except (ImportError, TypeError, AttributeError):
        event_obj: dict[str, Any] = {
            "schema_version": "1.0",
            "event_id": f"evt-{uuid.uuid4().hex[:12]}",
            "idempotency_key": idempotency_key,
            "event": "smartscript.deopt_bailout",
            "ts_utc": _utc_now_iso(),
            "source": "fractalpus.smartscripts.runtime",
            "payload": payload,
        }
        events_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(events_path, event_obj)
        return event_obj


def _enqueue_canary_skill(
    store_dir: Path,
    skill_id: str,
    *,
    reason: str,
    failure_class: str,
) -> None:
    """Record a skill in ``<store_dir>/canary_queue.json`` for SmartScriptCanary."""
    queue_path = store_dir / "canary_queue.json"
    with _get_store_queue_lock(store_dir):
        existing: dict[str, Any] = {}
        if queue_path.is_file():
            try:
                loaded = json.loads(queue_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
                else:
                    _quarantine_corrupt_file(queue_path, "canary_queue_not_dict")
            except (OSError, json.JSONDecodeError) as exc:
                _quarantine_corrupt_file(queue_path, f"canary_queue_read_error: {exc}")
        items = existing.get("skills")
        if not isinstance(items, dict):
            if items is not None:
                _quarantine_corrupt_file(queue_path, "canary_queue_skills_not_dict")
            items = {}
        items[skill_id] = {
            "skill_id": skill_id,
            "failure_class": failure_class,
            "reason": str(reason)[:512],
            "enqueued_utc": _utc_now_iso(),
        }
        _atomic_write_json(
            queue_path,
            {
                "schema_version": "1.0",
                "updated_utc": _utc_now_iso(),
                "skills": items,
            },
        )


def _discover_versions(skill_path: Path) -> list[int]:
    """Return sorted version integers found in ``v<N>.manifest.json`` files."""
    versions: list[int] = []
    if not skill_path.is_dir():
        return versions
    for entry in skill_path.iterdir():
        if not entry.is_file():
            continue
        match = _VERSION_MANIFEST_RE.match(entry.name)
        if match:
            versions.append(int(match.group(1)))
    return sorted(set(versions))


def _read_skill_health_state(
    skill_dir: Path,
    *,
    degraded: bool = False,
    enabled: bool = True,
    rollback_disabled: bool = False,
) -> str:
    """Resolve a skill's health_state from ``health.json`` and ``active.json`` with manifest fallbacks.

    Honors veto states (``retired``, ``quarantined``) across either record and
    falls back to ``active.json`` when ``health.json`` is missing or ``unknown``.
    """
    records: list[dict[str, Any]] = []
    for filename in ("health.json", "active.json"):
        path = skill_dir / filename
        if not path.is_file():
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, dict):
            records.append(loaded)

    def _extract_state(rec: dict[str, Any]) -> str:
        for key in ("health_state", "health", "skill_status", "status", "state"):
            val = rec.get(key)
            if isinstance(val, str) and val.strip():
                norm = val.strip().lower()
                if norm == "active":
                    return "healthy"
                return norm
        return ""

    observed_states = {_extract_state(rec) for rec in records}
    for veto in ("retired", "quarantined"):
        if veto in observed_states or any(rec.get(veto) is True for rec in records):
            return veto
    if "degraded" in observed_states or any(rec.get("degraded") is True for rec in records):
        return "degraded"
    if "cooling" in observed_states:
        return "cooling"

    file_state = ""
    for rec in records:
        cand = _extract_state(rec)
        if cand and cand != "unknown":
            file_state = cand
            break
    if file_state:
        return file_state
    if degraded or rollback_disabled:
        return "degraded"
    if not enabled:
        return "disabled"
    return "healthy"


def _resolve_placeholder(
    expr: str,
    inputs: dict[str, Any],
    step_outputs: list[dict[str, Any]],
) -> Any:
    """Resolve ``input_key`` or ``steps.<idx>.outputs.<nested.path>``."""
    if expr.startswith("steps."):
        parts = expr.split(".")
        if len(parts) < 4 or parts[2] != "outputs":
            raise KeyError(f"invalid step placeholder {expr!r}")
        idx_str = parts[1]
        if not idx_str.isdigit():
            raise KeyError(f"invalid step index in placeholder {expr!r}")
        idx = int(idx_str)
        if idx < 0 or idx >= len(step_outputs):
            raise IndexError(f"step index {idx} out of range for placeholder {expr!r}")
        step_entry = step_outputs[idx]
        current: Any = step_entry.get("outputs", {}) if isinstance(step_entry, dict) else {}
        for part in parts[3:]:
            if isinstance(current, dict):
                if part not in current:
                    raise KeyError(f"missing output field {part!r} in placeholder {expr!r}")
                current = current[part]
            elif isinstance(current, list):
                if not part.isdigit():
                    raise KeyError(f"invalid list index {part!r} in placeholder {expr!r}")
                list_idx = int(part)
                if list_idx < 0 or list_idx >= len(current):
                    raise IndexError(f"list index {list_idx} out of range in placeholder {expr!r}")
                current = current[list_idx]
            else:
                raise KeyError(f"cannot traverse {part!r} in placeholder {expr!r}")
        return copy.deepcopy(current)

    if expr not in inputs:
        raise KeyError(f"missing input key {expr!r}")
    return copy.deepcopy(inputs[expr])


class _SignedMissingStepIndexManifest(SmartScriptManifest):
    """Signed manifest loaded with missing ``step_index``; fails integrity honestly."""

    def verify_integrity(self, script_path: Path | str | None = None) -> tuple[bool, str]:
        return False, "manifest_sha256 mismatch: missing step_index in signed manifest"


def _normalize_legacy_manifest_dict(
    raw: dict[str, Any],
    *,
    skill_id: str = "",
    default_version: int = 1,
) -> tuple[dict[str, Any], bool]:
    """Normalize missing legacy fields in-memory without altering signatures or disk files.

    Returns ``(normalized_dict, signed_missing_step_index)``.
    """
    if not isinstance(raw, dict):
        raise ValueError("SmartScriptManifest must be a dict")  # noqa: TRY004
    raw_steps = raw.get("steps")
    is_unsigned_legacy = not str(raw.get("manifest_sha256") or "").strip()

    needs_norm = False
    signed_missing_step_index = False
    if isinstance(raw_steps, list):
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            if "step_index" not in step or step.get("step_index") is None:
                needs_norm = True
                if not is_unsigned_legacy:
                    signed_missing_step_index = True
                break
            if is_unsigned_legacy and (
                not step.get("step_kind")
                or not step.get("modality")
                or not step.get("action")
                or not isinstance(step.get("params"), dict)
            ):
                needs_norm = True
                break
    if is_unsigned_legacy and (
        "skill_id" not in raw or "workflow_name" not in raw or "version" not in raw
    ):
        needs_norm = True
    if not needs_norm:
        return raw, False

    normalized = copy.deepcopy(raw)
    if is_unsigned_legacy:
        if skill_id and not normalized.get("skill_id"):
            normalized["skill_id"] = skill_id
        if not normalized.get("workflow_name"):
            normalized["workflow_name"] = str(normalized.get("skill_id") or skill_id)
        if normalized.get("version") is None:
            normalized["version"] = int(default_version)

    if isinstance(normalized.get("steps"), list):
        norm_steps: list[Any] = []
        for idx, step in enumerate(normalized["steps"]):
            if not isinstance(step, dict):
                norm_steps.append(step)
                continue
            s = dict(step)
            if "step_index" not in s or s.get("step_index") is None:
                s["step_index"] = idx
                if not is_unsigned_legacy:
                    signed_missing_step_index = True
            if is_unsigned_legacy:
                if not s.get("step_kind"):
                    s["step_kind"] = str(s.get("kind") or "shell")
                if not s.get("modality"):
                    s["modality"] = "cli"
                if not s.get("action"):
                    s["action"] = str(s.get("command") or s["step_kind"])
                if not isinstance(s.get("params"), dict):
                    raw_cmd = s.get("command")
                    if s["step_kind"] == "shell" and isinstance(raw_cmd, str) and raw_cmd.strip():
                        try:
                            argv = shlex.split(raw_cmd, posix=(os.name != "nt"))
                            if os.name == "nt":
                                argv = [
                                    tok[1:-1]
                                    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"')
                                    else tok
                                    for tok in argv
                                ]
                        except ValueError:
                            argv = [raw_cmd]
                        s["params"] = {"argv": argv}
                    else:
                        s["params"] = {}
            norm_steps.append(s)
        normalized["steps"] = norm_steps

    return normalized, signed_missing_step_index


class SmartScriptStore:
    """On-disk store for versioned SmartScript manifests and scripts."""

    def __init__(
        self,
        store_dir: Path | str = ".ops/smartscripts",
        *,
        include_builtin: bool = True,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.include_builtin = bool(include_builtin)
        self._locks_guard = threading.Lock()
        self._skill_locks: dict[str, threading.Lock] = {}

    def _get_skill_lock(self, skill_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._skill_locks.get(skill_id)
            if lock is None:
                lock = threading.Lock()
                self._skill_locks[skill_id] = lock
            return lock

    def store_hierarchy(self) -> list[Path]:
        """Return deduplicated store directories in precedence order."""
        return resolve_smartscript_store_hierarchy(self.store_dir)

    def skill_dir(self, skill_id: str) -> Path:
        """Return the directory path for ``skill_id`` in ``self.store_dir``, rejecting traversal."""
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise ValueError("skill_id must be a non-empty string")
        if "/" in skill_id or "\\" in skill_id or ".." in skill_id:
            raise ValueError(f"invalid skill_id {skill_id!r}: path traversal rejected")
        return self.store_dir / skill_id

    def resolve_skill_dir(self, skill_id: str) -> Path:
        """Resolve ``skill_id`` across the store hierarchy, falling back to ``skill_dir``."""
        default_dir = self.skill_dir(skill_id)
        for layer_dir in self.store_hierarchy():
            candidate = layer_dir / skill_id
            if candidate.is_dir() and (
                (candidate / "active.json").is_file() or _discover_versions(candidate)
            ):
                return candidate
        return default_dir

    def list_skills(self) -> list[dict[str, Any]]:
        """Scan the SmartScript store hierarchy and return deduplicated summary dicts."""
        builtin_catalog: dict[str, Any] = {}
        try:
            from fractalpus.smartscripts.fleet_ops import get_fleet_catalog

            builtin_catalog = get_fleet_catalog()
        except ImportError:
            pass
        builtin_ids = set(builtin_catalog.keys())

        results: list[dict[str, Any]] = []
        disk_ids: set[str] = set()
        for layer_dir in self.store_hierarchy():
            if not layer_dir.is_dir():
                continue
            for entry in sorted(layer_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir():
                    continue
                skill_id = entry.name
                if (
                    skill_id in disk_ids
                    or skill_id in _INTERNAL_METADATA_STEMS
                    or skill_id.endswith(".smartscript")
                ):
                    continue
                active_path = entry / "active.json"
                versions = _discover_versions(entry)
                if not active_path.is_file() and not versions:
                    continue
                disk_ids.add(skill_id)
                summary: dict[str, Any] = {
                    "skill_id": skill_id,
                    "workflow_name": skill_id,
                    "active_version": None,
                    "versions": versions,
                    "enabled": False,
                    "rollback_disabled": False,
                    "degraded": False,
                    "provenance": "live_execution",
                    "step_count": 0,
                    "store_path": str(entry),
                    "builtin": skill_id in builtin_ids,
                    "materialized": True,
                }
                try:
                    active_version = self.get_active_version(skill_id)
                    manifest, _, _ = self.load_manifest(skill_id, active_version)
                    summary.update(
                        {
                            "workflow_name": manifest.workflow_name,
                            "active_version": active_version,
                            "versions": versions or [active_version],
                            "enabled": bool(manifest.enabled),
                            "rollback_disabled": bool(manifest.rollback_disabled),
                            "degraded": bool(manifest.degraded),
                            "provenance": manifest.provenance,
                            "step_count": len(manifest.steps),
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    summary["error"] = f"{type(exc).__name__}: {exc}"
                summary["health_state"] = _read_skill_health_state(
                    entry,
                    degraded=bool(summary.get("degraded", False)),
                    enabled=bool(summary.get("enabled", True)),
                    rollback_disabled=bool(summary.get("rollback_disabled", False)),
                )
                results.append(summary)

        if self.include_builtin:
            for skill_id, spec in sorted(builtin_catalog.items()):
                if skill_id in disk_ids:
                    continue
                results.append(
                    {
                        "skill_id": skill_id,
                        "workflow_name": getattr(spec, "workflow_name", skill_id),
                        "active_version": 1,
                        "versions": [1],
                        "enabled": True,
                        "rollback_disabled": False,
                        "degraded": False,
                        "health_state": _read_skill_health_state(
                            self.skill_dir(skill_id),
                            degraded=False,
                            enabled=True,
                            rollback_disabled=False,
                        ),
                        "provenance": "live_execution",
                        "step_count": len(getattr(spec, "steps", ())),
                        "store_path": str(self.skill_dir(skill_id)),
                        "builtin": True,
                        "materialized": False,
                    }
                )
        return results

    def ensure_builtin(self, skill_id: str) -> bool:
        """Materialize a built-in fleet skill on disk if not yet present in any layer."""
        if not self.include_builtin:
            return False
        with self._get_skill_lock(skill_id):
            resolved = self.resolve_skill_dir(skill_id)
            if (
                resolved.is_dir()
                and (resolved / "v1_script.py").is_file()
                and (resolved / "v1.manifest.json").is_file()
                and (resolved / "active.json").is_file()
            ):
                return False
            sdir = self.skill_dir(skill_id)
            if (
                sdir.is_dir()
                and (sdir / "v1_script.py").is_file()
                and (sdir / "v1.manifest.json").is_file()
                and (sdir / "active.json").is_file()
            ):
                return False
            try:
                from fractalpus.smartscripts.fleet_ops import (
                    get_fleet_catalog,
                    materialize_fleet_skill,
                )
            except ImportError:
                return False
            if skill_id not in get_fleet_catalog():
                return False
            materialize_fleet_skill(skill_id, self.store_dir)
            return True

    def get_active_version(self, skill_id: str) -> int:
        """Return the active version integer for ``skill_id``."""
        sdir = self.resolve_skill_dir(skill_id)
        if not sdir.is_dir():
            raise FileNotFoundError(f"skill directory not found: {sdir}")
        active_path = sdir / "active.json"
        if active_path.is_file():
            data = json.loads(active_path.read_text(encoding="utf-8"))
            if "active_version" not in data:
                raise ValueError(f"active.json missing 'active_version': {active_path}")
            return int(data["active_version"])
        raise FileNotFoundError(f"no active version for skill {skill_id!r} in {sdir}")

    def load_manifest(
        self,
        skill_id: str,
        version: int | None = None,
    ) -> tuple[SmartScriptManifest, Path, Path]:
        """Load ``(manifest, manifest_path, script_path)`` for ``skill_id``."""
        sdir = self.resolve_skill_dir(skill_id)
        if (
            self.include_builtin
            and (version is None or version == 1)
            and sdir == self.skill_dir(skill_id)
            and self.ensure_builtin(skill_id)
        ):
            sdir = self.resolve_skill_dir(skill_id)
        resolved_version = self.get_active_version(skill_id) if version is None else int(version)
        manifest_path = sdir / f"v{resolved_version}.manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"manifest not found: {manifest_path}")
        manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_data, signed_missing_step_index = _normalize_legacy_manifest_dict(
            manifest_raw,
            skill_id=skill_id,
            default_version=resolved_version,
        )
        manifest_cls = (
            _SignedMissingStepIndexManifest
            if signed_missing_step_index
            else SmartScriptManifest
        )
        manifest = manifest_cls.from_dict(manifest_data)
        script_name = manifest.script_filename or f"v{resolved_version}_script.py"
        script_path = sdir / script_name
        return manifest, manifest_path, script_path

    def rollback(
        self,
        skill_id: str,
        to_version: int,
        reason: str = "operator_rollback",
    ) -> dict[str, Any]:
        """Atomically roll ``active.json`` back to an integrity-verified version."""
        target_version = int(to_version)
        sdir = self.skill_dir(skill_id)
        active_path = sdir / "active.json"

        prev_version: int | None = None
        existing: dict[str, Any] = {}
        if active_path.is_file():
            existing = json.loads(active_path.read_text(encoding="utf-8"))
            if "active_version" in existing and existing["active_version"] is not None:
                prev_version = int(existing["active_version"])

        manifest, src_manifest_path, script_path = self.load_manifest(skill_id, target_version)
        if not script_path.is_file():
            raise FileNotFoundError(f"script file not found for rollback target: {script_path}")

        ok, integrity_reason = manifest.verify_integrity(script_path)
        if not ok:
            raise ValueError(
                f"rollback target {skill_id}@v{target_version} failed integrity check: {integrity_reason}"
            )

        if src_manifest_path.resolve().parent != sdir.resolve():
            sdir.mkdir(parents=True, exist_ok=True)
            _atomic_copy_file(script_path, sdir / script_path.name)
            _atomic_copy_file(src_manifest_path, sdir / src_manifest_path.name)

        versions = sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {target_version})
        history = list(existing.get("history", []))
        history.append(
            {
                "action": "rollback",
                "from_version": prev_version,
                "to_version": target_version,
                "reason": reason,
                "timestamp_utc": _utc_now_iso(),
            }
        )
        updated: dict[str, Any] = {
            "skill_id": skill_id,
            "active_version": target_version,
            "versions": versions,
            "history": history,
        }
        _atomic_write_json(active_path, updated)
        return updated

    def migrate_legacy_manifest(
        self,
        manifest_path: Path,
        *,
        skill_id: str | None = None,
        version_hint: int | None = None,
        dry_run: bool = False,
        backup_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Classify and safely migrate a single manifest if it is proven legacy schema drift.

        NEVER re-signs a tampered or corrupt manifest.
        """
        mpath = Path(manifest_path)
        sid = skill_id or mpath.parent.name
        if version_hint is None:
            match = _VERSION_MANIFEST_RE.match(mpath.name)
            version_hint = int(match.group(1)) if match else 1

        try:
            raw_data = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            return {
                "status": "tampered",
                "skill_id": sid,
                "version": version_hint,
                "path": str(mpath),
                "reason": f"corrupt manifest JSON: {exc}",
            }

        if not isinstance(raw_data, dict):
            return {
                "status": "tampered",
                "skill_id": sid,
                "version": version_hint,
                "path": str(mpath),
                "reason": "corrupt manifest: root is not a JSON object",
            }

        try:
            normalized, _ = _normalize_legacy_manifest_dict(
                raw_data,
                skill_id=sid,
                default_version=version_hint,
            )
            manifest = SmartScriptManifest.from_dict(normalized)
        except (KeyError, ValueError, TypeError) as exc:
            return {
                "status": "tampered",
                "skill_id": sid,
                "version": version_hint,
                "path": str(mpath),
                "reason": f"corrupt manifest schema: {exc}",
            }

        script_name = manifest.script_filename or f"v{manifest.version}_script.py"
        script_path = mpath.parent / script_name
        status, detail = manifest.classify_integrity(
            script_path if script_path.is_file() else None,
            raw_manifest=raw_data,
        )

        if status == "valid":
            return {
                "status": "skipped",
                "skill_id": manifest.skill_id,
                "version": manifest.version,
                "path": str(mpath),
                "reason": detail,
            }

        if status != "legacy_schema_drift":
            return {
                "status": "tampered",
                "skill_id": manifest.skill_id,
                "version": manifest.version,
                "path": str(mpath),
                "reason": detail,
            }

        old_sha = manifest.manifest_sha256
        new_sha = manifest.compute_sha256()
        backup_path_str: str | None = None
        if not dry_run:
            if backup_dir is None:
                stamp = _utc_now_iso().replace(":", "").replace("-", "")
                backup_dir = self.store_dir / ".migration_backups" / stamp
            backup_path = backup_dir / manifest.skill_id / mpath.name
            _atomic_copy_file(mpath, backup_path)
            backup_path_str = str(backup_path)
            manifest.manifest_sha256 = new_sha
            manifest.save(mpath)

        return {
            "status": "migrated",
            "skill_id": manifest.skill_id,
            "version": manifest.version,
            "path": str(mpath),
            "reason": detail,
            "old_sha256": old_sha,
            "new_sha256": new_sha,
            "backup_path": backup_path_str,
        }

    def auto_migrate_legacy_manifests(self, dry_run: bool = False) -> dict[str, Any]:
        """Scan ``self.store_dir`` and safely auto-migrate proven legacy schema-drift manifests."""
        from fractalpus.smartscripts.compiler import refresh_capability_index

        migrated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        tampered: list[dict[str, Any]] = []

        stamp = _utc_now_iso().replace(":", "").replace("-", "")
        backup_dir = self.store_dir / ".migration_backups" / stamp
        skip_names = _INTERNAL_METADATA_STEMS | {"history", "exports_s2", ".migration_backups"}

        if self.store_dir.is_dir():
            for entry in sorted(self.store_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.name in skip_names or entry.name.startswith("."):
                    continue
                manifest_files: list[tuple[int | None, Path]] = []
                for child in sorted(entry.iterdir(), key=lambda p: p.name):
                    if not child.is_file():
                        continue
                    match = _VERSION_MANIFEST_RE.match(child.name)
                    if match:
                        manifest_files.append((int(match.group(1)), child))
                if not manifest_files:
                    continue
                for ver_hint, mpath in manifest_files:
                    result = self.migrate_legacy_manifest(
                        mpath,
                        skill_id=entry.name,
                        version_hint=ver_hint,
                        dry_run=dry_run,
                        backup_dir=backup_dir,
                    )
                    r_status = result.pop("status", "tampered")
                    if r_status == "migrated":
                        migrated.append(result)
                    elif r_status == "skipped":
                        skipped.append(result)
                    else:
                        tampered.append(result)

        if not dry_run and migrated:
            try:
                refresh_capability_index(self.store_dir)
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                logger.warning("Failed to refresh capability_index.json after migration: %s", exc)

        used_backup_dir = str(backup_dir) if (not dry_run and migrated) else None
        return {
            "applied": not dry_run,
            "dry_run": bool(dry_run),
            "backup_dir": used_backup_dir,
            "migrated_count": len(migrated),
            "skipped_count": len(skipped),
            "tampered_count": len(tampered),
            "migrated": migrated,
            "skipped": skipped,
            "tampered": tampered,
        }
