"""On-disk SmartScriptStore, atomic JSON writes, and manifest normalization helpers."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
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
        f"{skill_id}|{deopt_code}|{failed_assertion}|{falsifying_receipt}".encode("utf-8")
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
    existing: dict[str, Any] = {}
    if queue_path.is_file():
        try:
            loaded = json.loads(queue_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
    items = existing.get("skills")
    if not isinstance(items, dict):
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
        raise ValueError("SmartScriptManifest must be a dict")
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

    def skill_dir(self, skill_id: str) -> Path:
        """Return the directory path for ``skill_id``, rejecting traversal."""
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise ValueError("skill_id must be a non-empty string")
        if "/" in skill_id or "\\" in skill_id or ".." in skill_id:
            raise ValueError(f"invalid skill_id {skill_id!r}: path traversal rejected")
        return self.store_dir / skill_id

    def list_skills(self) -> list[dict[str, Any]]:
        """Scan ``store_dir`` and return summary dicts for discovered skills."""
        builtin_catalog: dict[str, Any] = {}
        try:
            from fractalpus.smartscripts.fleet_ops import get_fleet_catalog

            builtin_catalog = get_fleet_catalog()
        except ImportError:
            pass
        builtin_ids = set(builtin_catalog.keys())

        results: list[dict[str, Any]] = []
        disk_ids: set[str] = set()
        if self.store_dir.is_dir():
            for entry in sorted(self.store_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir():
                    continue
                active_path = entry / "active.json"
                versions = _discover_versions(entry)
                if not active_path.is_file() and not versions:
                    continue
                skill_id = entry.name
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
                except Exception as exc:
                    summary["error"] = f"{type(exc).__name__}: {exc}"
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
                        "provenance": "live_execution",
                        "step_count": len(getattr(spec, "steps", ())),
                        "store_path": str(self.skill_dir(skill_id)),
                        "builtin": True,
                        "materialized": False,
                    }
                )
        return results

    def ensure_builtin(self, skill_id: str) -> bool:
        """Materialize a built-in fleet skill on disk if not yet present or incomplete."""
        if not self.include_builtin:
            return False
        with self._get_skill_lock(skill_id):
            sdir = self.skill_dir(skill_id)
            if (
                sdir.is_dir()
                and (sdir / "v1_script.py").is_file()
                and (sdir / "v1.manifest.json").is_file()
                and (sdir / "active.json").is_file()
            ):
                return False
            try:
                from fractalpus.smartscripts.fleet_ops import get_fleet_catalog, materialize_fleet_skill
            except ImportError:
                return False
            if skill_id not in get_fleet_catalog():
                return False
            materialize_fleet_skill(skill_id, self.store_dir)
            return True

    def get_active_version(self, skill_id: str) -> int:
        """Return the active version integer for ``skill_id``."""
        sdir = self.skill_dir(skill_id)
        if not sdir.is_dir():
            raise FileNotFoundError(f"skill directory not found: {sdir}")
        active_path = sdir / "active.json"
        if active_path.is_file():
            data = json.loads(active_path.read_text(encoding="utf-8"))
            if "active_version" not in data:
                raise ValueError(f"active.json missing 'active_version': {active_path}")
            return int(data["active_version"])
        versions = _discover_versions(sdir)
        if not versions:
            raise FileNotFoundError(f"no manifest versions found for skill {skill_id!r} in {sdir}")
        return max(versions)

    def load_manifest(
        self,
        skill_id: str,
        version: int | None = None,
    ) -> tuple[SmartScriptManifest, Path, Path]:
        """Load ``(manifest, manifest_path, script_path)`` for ``skill_id``."""
        sdir = self.skill_dir(skill_id)
        if self.include_builtin and (version is None or version == 1):
            self.ensure_builtin(skill_id)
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

        manifest, _, script_path = self.load_manifest(skill_id, target_version)
        if not script_path.is_file():
            raise FileNotFoundError(f"script file not found for rollback target: {script_path}")

        ok, integrity_reason = manifest.verify_integrity(script_path)
        if not ok:
            raise ValueError(
                f"rollback target {skill_id}@v{target_version} failed integrity check: {integrity_reason}"
            )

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
