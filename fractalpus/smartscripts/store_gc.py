"""SmartScripts store garbage collector and manifest integrity repair.

Pure Python 3.10+ stdlib, zero external dependencies.
Uses atomic temp-file + ``os.replace`` writes for all mutations.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text as _fs_atomic_write_text
from fractalpus.smartscripts.healer import sync_health_record_fields
from fractalpus.smartscripts_cells.effectiveness_drift_monitor import (
    STATUS_INVALID_INPUT,
    evaluate_effectiveness_drift,
    load_drift_samples_from_store,
)

__all__ = [
    "is_noise_skill_id",
    "prune_old_script_versions",
    "prune_version_bloat",
    "repair_manifest_integrity",
    "run_store_gc",
]

_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_VERSION_SCRIPT_RE = re.compile(r"^v(\d+)(?:_script)?\.py$")

_NOISE_ID_FRAGMENTS: tuple[str, ...] = (
    "set-location",
    "write-host",
    "write-hos",
    "write-output",
    "write-outp",
    "pop-location",
    "pop-locat",
    "push-location",
    "push-locat",
    "lastexitcode",
    "env-pythonpath",
    "get-childitem",
    "select-object",
    "out-null",
)

_TRAILING_HEX_HASH_RE = re.compile(r"^[0-9a-f]{6,12}$")

_JIT_NOISE_CONTROL_TOKENS: frozenset[str] = frozenset(
    {
        "if",
        "else",
        "elif",
        "rc",
        "rc2",
        "rc3",
        "r1",
        "r",
        "ec",
        "p",
        "pt",
        "py",
    }
)

_SHELL_FRAGMENT_START_RE = re.compile(
    r"^\s*(?:"
    r"set-location\b|"
    r"write-host\b|"
    r"write-output\b|"
    r"pop-location\b|"
    r"push-location\b|"
    r"\$lastexitcode\b|"
    r"\$env:[a-z_][a-z0-9_]*\s*="
    r")",
    re.IGNORECASE,
)

_SHELL_FRAGMENT_ANY_RE = re.compile(
    r"(?:"
    r"\bset-location\b|"
    r"\bwrite-host\b|"
    r"\bwrite-output\b|"
    r"\bpop-location\b|"
    r"\bpush-location\b|"
    r"\$lastexitcode\b|"
    r"\$env:[a-z_][a-z0-9_]*\s*="
    r")",
    re.IGNORECASE,
)

_POWERSHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:powershell|pwsh)(?:\.exe)?\s+(?:-[a-z]+\s+)*-(?:command|c)\s+(?P<inner>.+)$",
    re.IGNORECASE | re.DOTALL,
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset({"history", "exports_s2", "receipts"})

_EPHEMERAL_PROVENANCES: frozenset[str] = frozenset(
    {"ephemeral", "unverified", "jit", "auto_mined"}
)

_TIMESTAMP_KEYS: tuple[str, ...] = (
    "compiled_at_utc",
    "updated_at_utc",
    "created_at_utc",
    "timestamp_utc",
)


def _validate_store_path(value: Any, name: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise TypeError(f"{name} must be a str or Path, got {type(value).__name__}")
    raw = str(value)
    if not raw.strip():
        raise ValueError(f"{name} must not be empty or whitespace-only")
    if "\x00" in raw:
        raise ValueError(f"{name} must not contain null bytes")
    return Path(value)


def _atomic_write_text(path: Path, text: str) -> Path:
    return _fs_atomic_write_text(path, text)


def _read_json_dict_checked(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object from disk, distinguishing missing from corrupt/unreadable.

    Returns ``(data, None)`` when valid, ``(None, None)`` when the file does not
    exist, and ``(None, error_message)`` when the file exists but cannot be read
    or does not decode to a JSON object.
    """
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        return None, f"unreadable or corrupt JSON in {path.name}: {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object in {path.name}, got {type(data).__name__}"
    return data, None


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    data, _ = _read_json_dict_checked(path)
    return data


def _extract_step_text(step: Any) -> str:
    if isinstance(step, str):
        return step.strip()
    if not isinstance(step, Mapping):
        return ""
    parts: list[str] = []
    action = step.get("action")
    if isinstance(action, str) and action.strip():
        parts.append(action.strip())
    params = step.get("params")
    if isinstance(params, Mapping):
        for key in ("command", "cmd", "script"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        argv = params.get("argv")
        if isinstance(argv, list) and argv:
            parts.append(" ".join(str(x) for x in argv).strip())
    return " | ".join(parts)


def _unwrap_powershell(text: str) -> str:
    match = _POWERSHELL_WRAPPER_RE.match(text.strip())
    if not match:
        return text.strip()
    inner = match.group("inner").strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in {'"', "'"}:
        return inner[1:-1].strip()
    return inner


def _step_is_shell_fragment(step: Any, *, is_jit: bool) -> str | None:
    """Return matched fragment label if the step is a pure shell fragment."""
    candidates: list[str] = []
    if isinstance(step, str):
        if step.strip():
            candidates.append(step.strip())
    elif isinstance(step, Mapping):
        params = step.get("params")
        if isinstance(params, Mapping):
            argv = params.get("argv")
            if isinstance(argv, list) and argv:
                # Check command passed to powershell -Command/-c if present.
                lowered_argv = [str(x).lower() for x in argv]
                if lowered_argv[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1] in {
                    "powershell",
                    "powershell.exe",
                    "pwsh",
                    "pwsh.exe",
                }:
                    for flag in ("-command", "-c"):
                        if flag in lowered_argv:
                            idx = lowered_argv.index(flag)
                            if idx + 1 < len(argv):
                                candidates.append(str(argv[idx + 1]).strip())
                else:
                    candidates.append(" ".join(str(x) for x in argv).strip())
            for key in ("command", "cmd", "script"):
                val = params.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
        action = step.get("action")
        if isinstance(action, str) and action.strip() and not candidates:
            candidates.append(action.strip())

    if not candidates:
        return None

    for raw in candidates:
        text = _unwrap_powershell(raw)
        if not text:
            continue
        start_match = _SHELL_FRAGMENT_START_RE.match(text)
        if start_match:
            return start_match.group(0).strip()
        if is_jit:
            any_match = _SHELL_FRAGMENT_ANY_RE.search(text)
            if any_match:
                return any_match.group(0).strip()
    return None


def _is_pinned(data: Mapping[str, Any] | None) -> bool:
    return isinstance(data, Mapping) and data.get("pinned") is True


def _is_active_entry(data: Mapping[str, Any] | None) -> bool:
    if not isinstance(data, Mapping):
        return False
    status = data.get("status")
    return (
        data.get("active") is True
        or (isinstance(status, str) and status.strip().lower() == "active")
    )


def _extract_referenced_skill_ids(index_data: Mapping[str, Any] | None) -> set[str]:
    referenced: set[str] = set()
    if not isinstance(index_data, Mapping):
        return referenced
    skills = index_data.get("skills")
    if isinstance(skills, Mapping):
        for key, meta in skills.items():
            if not (isinstance(key, str) and key.strip()):
                continue
            if isinstance(meta, Mapping) and (
                meta.get("pinned") is True
                or meta.get("protected") is True
                or meta.get("active") is True
            ):
                referenced.add(key.strip())
    elif isinstance(skills, list):
        for item in skills:
            if isinstance(item, Mapping) and (
                item.get("pinned") is True
                or item.get("protected") is True
                or item.get("active") is True
            ):
                sid = item.get("skill_id")
                if isinstance(sid, str) and sid.strip():
                    referenced.add(sid.strip())
    entries = index_data.get("entries")
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, Mapping) and (
                item.get("pinned") is True
                or item.get("protected") is True
                or item.get("active") is True
            ):
                sid = item.get("skill_id")
                if isinstance(sid, str) and sid.strip():
                    referenced.add(sid.strip())
    return referenced


def _has_receipts(entry: Path) -> bool:
    if (entry / "receipt.json").is_file() or (entry / "receipts.json").is_file():
        return True
    receipts_dir = entry / "receipts"
    if receipts_dir.is_dir():
        try:
            return any(receipts_dir.iterdir())
        except OSError:
            return True
    return False


def _classify_jit_noise_id(normalized: str) -> str | None:
    """Return a noise reason if a ``jit-*`` skill ID is an auto-mined fragment."""
    for frag in _NOISE_ID_FRAGMENTS:
        if frag in normalized:
            return f"jit_noise_fragment_id:{frag}"

    tokens = [tok for tok in normalized[4:].split("-") if tok]
    if tokens and _TRAILING_HEX_HASH_RE.match(tokens[-1]):
        tokens = tokens[:-1]

    for idx in range(len(tokens) - 1):
        if tokens[idx] == tokens[idx + 1]:
            return f"jit_duplicate_token:{tokens[idx]}"

    for tok in tokens:
        if tok in _JIT_NOISE_CONTROL_TOKENS:
            return f"jit_shell_fragment_token:{tok}"

    return None


def is_noise_skill_id(
    skill_id: str,
    manifest_data: Mapping[str, Any] | None = None,
    *,
    active_data: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(is_noise, reason)`` for low-signal auto-mined shell fragments.

    Strictly protects all non-``jit-`` curated/active skills and any skill marked
    ``pinned: true`` in its manifest or ``active.json``.
    """
    normalized = str(skill_id or "").strip().lower()
    if not normalized.startswith("jit-"):
        return False, None
    if _is_pinned(manifest_data) or _is_pinned(active_data):
        return False, None

    id_reason = _classify_jit_noise_id(normalized)
    if id_reason is not None:
        return True, id_reason

    if isinstance(manifest_data, Mapping):
        steps = manifest_data.get("steps")
        if isinstance(steps, list) and steps:
            matched_fragments: list[str] = []
            non_empty_steps = 0
            for step in steps:
                if not _extract_step_text(step):
                    continue
                non_empty_steps += 1
                frag = _step_is_shell_fragment(step, is_jit=True)
                if frag is None:
                    matched_fragments = []
                    break
                matched_fragments.append(frag)
            if non_empty_steps > 0 and len(matched_fragments) == non_empty_steps:
                uniq = sorted({f.lower() for f in matched_fragments})
                return True, f"manifest_shell_fragment_steps:{','.join(uniq)}"

    return False, None


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _find_manifest_files(skill_dir: Path) -> list[tuple[int | None, Path]]:
    versioned: list[tuple[int, Path]] = []
    try:
        children = list(skill_dir.iterdir())
    except OSError:
        return []
    for child in children:
        if child.is_symlink() or not child.is_file():
            continue
        match = _VERSION_MANIFEST_RE.match(child.name)
        if match:
            versioned.append((int(match.group(1)), child))
    versioned.sort(key=lambda item: item[0])
    results: list[tuple[int | None, Path]] = [(ver, path) for ver, path in versioned]
    legacy = skill_dir / "manifest.json"
    if legacy.is_file() and not legacy.is_symlink():
        results.append((None, legacy))
    return results


def _load_primary_manifest_checked(skill_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load the primary manifest dict and report any corrupt/unreadable metadata."""
    version_files: dict[int, Path] = {}
    try:
        children = list(skill_dir.iterdir())
    except OSError as exc:
        return None, f"failed to list skill directory: {exc}"
    for child in children:
        if not child.is_file():
            continue
        match = _VERSION_MANIFEST_RE.match(child.name)
        if match:
            version_files[int(match.group(1))] = child

    active_data, active_err = _read_json_dict_checked(skill_dir / "active.json")
    if active_err is not None:
        return None, active_err
    raw_active_ver = (active_data or {}).get("active_version")
    manifest_path: Path | None = None
    if type(raw_active_ver) is int and raw_active_ver in version_files:
        manifest_path = version_files[raw_active_ver]
    elif version_files:
        manifest_path = version_files[max(version_files)]
    elif (skill_dir / "manifest.json").is_file():
        manifest_path = skill_dir / "manifest.json"
    if manifest_path is None:
        return None, None
    return _read_json_dict_checked(manifest_path)


def _load_primary_manifest_dict(skill_dir: Path) -> dict[str, Any] | None:
    data, _ = _load_primary_manifest_checked(skill_dir)
    return data


def _compute_dir_age_days(
    skill_dir: Path,
    manifest_data: Mapping[str, Any] | None,
    now_utc: datetime,
) -> float:
    ts: datetime | None = None
    if isinstance(manifest_data, Mapping):
        for key in _TIMESTAMP_KEYS:
            ts = _parse_iso_utc(manifest_data.get(key))
            if ts is not None:
                break
    if ts is None:
        try:
            mtime = skill_dir.stat().st_mtime
            ts = datetime.fromtimestamp(mtime, tz=timezone.utc)
        except OSError:
            return 0.0
    delta_s = max(0.0, (now_utc - ts).total_seconds())
    return delta_s / 86400.0


def _is_legacy_day0_manifest(raw_data: Mapping[str, Any]) -> bool:
    """Return True for legacy ``day0_awakening`` v1.0 manifests lacking ``step_index``."""
    if str(raw_data.get("seeded_by") or "").strip() != "day0_awakening":
        return False
    if str(raw_data.get("schema_version") or "").strip() != "1.0":
        return False
    steps = raw_data.get("steps")
    if not isinstance(steps, list) or not steps:
        return False
    return any(isinstance(step, Mapping) and "step_index" not in step for step in steps)


def _normalize_legacy_day0_manifest(
    raw_data: Mapping[str, Any],
    *,
    skill_dir: Path,
    version_hint: int | None,
) -> dict[str, Any]:
    """Normalize a legacy ``day0_awakening`` v1.0 manifest to ``SmartScriptManifest`` shape."""
    normalized = dict(raw_data)
    version = int(normalized.get("version") or version_hint or 1)
    normalized["version"] = version
    normalized.setdefault("skill_id", skill_dir.name)
    normalized.setdefault("workflow_name", normalized["skill_id"])
    # Preserve honest provenance — never fabricate live_execution during repair.
    if not str(normalized.get("provenance") or "").strip():
        normalized["provenance"] = "seeded_unverified"
    if "verified_run_count" not in normalized:
        normalized["verified_run_count"] = 0
    if not str(normalized.get("script_filename") or "").strip():
        normalized["script_filename"] = f"v{version}_script.py"

    normalized_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(normalized.get("steps") or []):
        if not isinstance(step, Mapping):
            continue
        if all(k in step for k in ("step_index", "step_kind", "modality", "action")):
            normalized_steps.append(dict(step))
            continue
        raw_kind = str(step.get("kind") or step.get("step_kind") or "shell").strip() or "shell"
        raw_cmd = str(step.get("command") or step.get("action") or "").strip()
        params = dict(step.get("params")) if isinstance(step.get("params"), Mapping) else {}
        if raw_cmd and "argv" not in params:
            try:
                params["argv"] = shlex.split(raw_cmd)
            except ValueError:
                params["argv"] = raw_cmd.split()
        raw_exit = step.get("expected_exit_code", 0)
        expected_exit = raw_exit if type(raw_exit) is int else 0
        normalized_steps.append(
            {
                "step_index": int(step.get("step_index", idx)),
                "step_kind": raw_kind,
                "modality": str(step.get("modality") or ("cli" if raw_kind == "shell" else raw_kind)),
                "action": str(step.get("action") or raw_cmd or raw_kind),
                "params": params,
                "expected_exit_code": expected_exit,
            }
        )
    normalized["steps"] = normalized_steps
    return normalized


def repair_manifest_integrity(
    skill_dir: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Repair missing/stale ``manifest_sha256`` seals without masking script tampering."""
    from fractalpus.smartscripts.compiler import (
        SmartScriptManifest,
        _sha256_hex,
        generate_script_source,
    )

    repaired: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    tampered: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    target_dir = _validate_store_path(skill_dir, "skill_dir")
    if target_dir.is_symlink():
        errors.append(
            {
                "skill_id": target_dir.name,
                "path": str(target_dir),
                "error": "refusing to repair symlinked skill directory",
            }
        )
        return {
            "repaired": repaired,
            "skipped": skipped,
            "tampered": tampered,
            "errors": errors,
        }
    if not target_dir.is_dir():
        return {
            "repaired": repaired,
            "skipped": skipped,
            "tampered": tampered,
            "errors": errors,
        }

    manifest_files = _find_manifest_files(target_dir)
    for version_hint, manifest_path in manifest_files:
        try:
            raw_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            errors.append(
                {
                    "skill_id": target_dir.name,
                    "version": version_hint,
                    "path": str(manifest_path),
                    "error": f"failed to parse manifest JSON: {exc}",
                }
            )
            continue

        if not isinstance(raw_data, dict):
            skipped.append(
                {
                    "skill_id": target_dir.name,
                    "version": version_hint,
                    "path": str(manifest_path),
                    "reason": "manifest_not_object",
                }
            )
            continue

        if manifest_path.name == "manifest.json" and not all(
            k in raw_data for k in ("skill_id", "workflow_name", "version")
        ):
            skipped.append(
                {
                    "skill_id": target_dir.name,
                    "version": version_hint,
                    "path": str(manifest_path),
                    "reason": "legacy_manifest_missing_required_fields",
                }
            )
            continue

        legacy_day0_normalized = False
        parse_input = raw_data
        if _is_legacy_day0_manifest(raw_data):
            parse_input = _normalize_legacy_day0_manifest(
                raw_data,
                skill_dir=target_dir,
                version_hint=version_hint,
            )
            legacy_day0_normalized = True

        try:
            manifest = SmartScriptManifest.from_dict(parse_input)
        except (KeyError, ValueError, TypeError) as exc:
            if manifest_path.name == "manifest.json":
                skipped.append(
                    {
                        "skill_id": target_dir.name,
                        "version": version_hint,
                        "path": str(manifest_path),
                        "reason": f"legacy_manifest_incompatible: {exc}",
                    }
                )
            else:
                errors.append(
                    {
                        "skill_id": target_dir.name,
                        "version": version_hint,
                        "path": str(manifest_path),
                        "error": f"failed to load manifest: {exc}",
                    }
                )
            continue

        script_hash_filled = False
        script_generated = False
        if manifest.script_filename:
            if "\x00" in manifest.script_filename or Path(manifest.script_filename).is_absolute():
                errors.append(
                    {
                        "skill_id": manifest.skill_id,
                        "version": manifest.version,
                        "path": str(manifest_path),
                        "error": f"invalid script_filename: {manifest.script_filename!r}",
                    }
                )
                continue
            script_path = target_dir / manifest.script_filename
            if script_path.is_symlink():
                errors.append(
                    {
                        "skill_id": manifest.skill_id,
                        "version": manifest.version,
                        "path": str(manifest_path),
                        "error": f"refusing to follow symlinked script_filename: {manifest.script_filename!r}",
                    }
                )
                continue
            try:
                resolved_target = target_dir.resolve()
                resolved_script = script_path.resolve()
            except (OSError, ValueError) as exc:
                errors.append(
                    {
                        "skill_id": manifest.skill_id,
                        "version": manifest.version,
                        "path": str(manifest_path),
                        "error": f"failed to resolve script_filename: {exc}",
                    }
                )
                continue
            if not resolved_script.is_relative_to(resolved_target):
                errors.append(
                    {
                        "skill_id": manifest.skill_id,
                        "version": manifest.version,
                        "path": str(manifest_path),
                        "error": f"script_filename escapes skill_dir: {manifest.script_filename!r}",
                    }
                )
                continue
            if script_path.is_file():
                try:
                    actual_script_sha = _sha256_hex(script_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError) as exc:
                    errors.append(
                        {
                            "skill_id": manifest.skill_id,
                            "version": manifest.version,
                            "path": str(script_path),
                            "error": f"failed to read script for sha256: {exc}",
                        }
                    )
                    continue

                if manifest.script_sha256:
                    if actual_script_sha != manifest.script_sha256:
                        tampered.append(
                            {
                                "skill_id": manifest.skill_id,
                                "version": manifest.version,
                                "path": str(manifest_path),
                                "script_path": str(script_path),
                                "reason": "script_sha256 mismatch; refusing to repair",
                            }
                        )
                        continue
                else:
                    manifest.script_sha256 = actual_script_sha
                    script_hash_filled = True
            elif legacy_day0_normalized and not manifest.script_sha256:
                try:
                    generated_source = generate_script_source(
                        manifest,
                        store_dir=resolved_target.parent,
                    )
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    errors.append(
                        {
                            "skill_id": manifest.skill_id,
                            "version": manifest.version,
                            "path": str(manifest_path),
                            "error": f"failed to generate legacy script: {exc}",
                        }
                    )
                    continue
                if not dry_run:
                    try:
                        _atomic_write_text(script_path, generated_source)
                    except OSError as exc:
                        errors.append(
                            {
                                "skill_id": manifest.skill_id,
                                "version": manifest.version,
                                "path": str(script_path),
                                "error": f"failed to write generated script: {exc}",
                            }
                        )
                        continue
                manifest.script_sha256 = _sha256_hex(generated_source)
                script_hash_filled = True
                script_generated = True

        expected_manifest_sha = manifest.compute_sha256()
        needs_manifest_seal = (
            legacy_day0_normalized
            or not manifest.manifest_sha256
            or manifest.manifest_sha256 != expected_manifest_sha
        )

        # Tamper boundary: NEVER silently re-sign a manifest whose non-empty
        # manifest_sha256 does not match any known legacy canonicalization.
        if (
            not legacy_day0_normalized
            and manifest.manifest_sha256
            and manifest.manifest_sha256 != expected_manifest_sha
        ):
            check_script: Path | None = None
            if manifest.script_filename:
                candidate = target_dir / manifest.script_filename
                if candidate.is_file():
                    check_script = candidate
            status, detail = manifest.classify_integrity(
                check_script,
                raw_manifest=raw_data,
            )
            if status == "tampered":
                tampered.append(
                    {
                        "skill_id": manifest.skill_id,
                        "version": manifest.version,
                        "path": str(manifest_path),
                        "reason": detail,
                    }
                )
                continue

        if script_hash_filled or needs_manifest_seal:
            if legacy_day0_normalized and script_generated:
                reason = "legacy_day0_normalized_and_script_generated"
            elif legacy_day0_normalized:
                reason = "legacy_day0_normalized"
            elif script_hash_filled and not manifest.manifest_sha256:
                reason = "missing_script_and_manifest_sha256"
            elif script_hash_filled:
                reason = "missing_script_sha256"
            elif not manifest.manifest_sha256:
                reason = "missing_manifest_sha256"
            else:
                reason = "manifest_sha256_mismatch"

            manifest.manifest_sha256 = expected_manifest_sha
            if not dry_run:
                try:
                    payload = json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
                    _atomic_write_text(manifest_path, payload)
                except OSError as exc:
                    errors.append(
                        {
                            "skill_id": manifest.skill_id,
                            "version": manifest.version,
                            "path": str(manifest_path),
                            "error": f"failed to write repaired manifest: {exc}",
                        }
                    )
                    continue

            repaired.append(
                {
                    "skill_id": manifest.skill_id,
                    "version": manifest.version,
                    "path": str(manifest_path),
                    "reason": reason,
                }
            )
        else:
            skipped.append(
                {
                    "skill_id": manifest.skill_id,
                    "version": manifest.version,
                    "path": str(manifest_path),
                    "reason": "already_valid",
                }
            )

    return {
        "repaired": repaired,
        "skipped": skipped,
        "tampered": tampered,
        "errors": errors,
    }


def _is_ephemeral_unverified(
    skill_id: str,
    manifest_data: Mapping[str, Any] | None,
) -> bool:
    if skill_id.strip().lower().startswith("jit-"):
        return True
    if not isinstance(manifest_data, Mapping):
        return False
    if manifest_data.get("ephemeral") is True:
        return True
    try:
        verified_runs = int(manifest_data.get("verified_run_count", 0) or 0)
    except (TypeError, ValueError):
        verified_runs = 0
    provenance = str(manifest_data.get("provenance", "")).strip().lower()
    return bool(verified_runs == 0 and provenance in _EPHEMERAL_PROVENANCES)


def _parse_active_version(active_data: Mapping[str, Any] | None) -> int | None:
    """Parse ``active_version`` from ``active.json`` as a positive/non-negative int."""
    if not isinstance(active_data, Mapping):
        return None
    raw = active_data.get("active_version")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower().removeprefix("v")
        if text.isdigit():
            return int(text)
    return None


def _collect_version_files(skill_dir: Path) -> dict[int, list[Path]]:
    """Collect versioned ``vN.manifest.json``, ``vN.py``, and ``vN_script.py`` files."""
    version_files: dict[int, list[Path]] = {}
    try:
        children = list(skill_dir.iterdir())
    except OSError:
        return {}
    for child in children:
        if child.is_symlink() or not child.is_file():
            continue
        match = _VERSION_MANIFEST_RE.match(child.name) or _VERSION_SCRIPT_RE.match(child.name)
        if match:
            ver = int(match.group(1))
            version_files.setdefault(ver, []).append(child)
    return version_files


def _collect_pinned_versions(
    skill_dir: Path,
    active_data: Mapping[str, Any] | None,
    version_files: Mapping[int, list[Path]],
) -> set[int]:
    """Return all version numbers pinned in ``active.json`` or ``vN.manifest.json``."""
    pinned: set[int] = set()
    if isinstance(active_data, Mapping):
        raw_pinned = active_data.get("pinned_versions")
        if isinstance(raw_pinned, list):
            for item in raw_pinned:
                if isinstance(item, bool):
                    continue
                if isinstance(item, int) and item in version_files:
                    pinned.add(item)
                elif isinstance(item, str):
                    text = item.strip().lower().removeprefix("v")
                    if text.isdigit() and int(text) in version_files:
                        pinned.add(int(text))
    for ver in version_files:
        manifest = _safe_read_json_dict(skill_dir / f"v{ver}.manifest.json")
        if _is_pinned(manifest):
            pinned.add(ver)
    return pinned


def _prune_skill_dir_versions(
    skill_dir: Path,
    active_data: Mapping[str, Any] | None,
    *,
    keep_latest: int = 3,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune old ``vN`` manifest/script pairs inside a single skill directory."""
    version_files = _collect_version_files(skill_dir)
    if not version_files:
        return {
            "pruned_files": [],
            "bytes_reclaimed": 0,
            "kept_versions": [],
            "removed_versions": [],
            "pinned_versions_preserved": [],
            "active_version_preserved": None,
        }

    all_versions = sorted(version_files)
    keep_n = max(1, int(keep_latest))
    keep: set[int] = set(all_versions[-keep_n:])

    active_ver = _parse_active_version(active_data)
    active_preserved: int | None = None
    if active_ver is not None and active_ver in version_files:
        keep.add(active_ver)
        active_preserved = active_ver
        active_manifest = _safe_read_json_dict(skill_dir / f"v{active_ver}.manifest.json")
        if isinstance(active_manifest, Mapping):
            parent_ver = active_manifest.get("parent_version")
            if type(parent_ver) is int and parent_ver in version_files:
                keep.add(parent_ver)

    pinned_versions = _collect_pinned_versions(skill_dir, active_data, version_files)
    keep.update(pinned_versions)

    pruned_files: list[str] = []
    bytes_reclaimed = 0
    removed_versions: list[int] = []
    for ver in all_versions:
        if ver in keep:
            continue
        removed_any = False
        for path in sorted(version_files[ver], key=lambda p: p.name):
            try:
                fsize = path.stat().st_size
            except OSError:
                fsize = 0
            if not dry_run:
                try:
                    path.unlink()
                except OSError:
                    continue
            pruned_files.append(str(path))
            bytes_reclaimed += fsize
            removed_any = True
        if removed_any:
            removed_versions.append(ver)

    if removed_versions and not dry_run and isinstance(active_data, Mapping):
        active_path = skill_dir / "active.json"
        if active_path.is_file():
            updated = dict(active_data)
            existing_versions = updated.get("versions")
            if isinstance(existing_versions, list):
                removed_set = set(removed_versions)
                updated["versions"] = sorted(
                    {
                        int(v)
                        for v in existing_versions
                        if type(v) is int and int(v) not in removed_set
                    }
                )
            _atomic_write_text(
                active_path, json.dumps(updated, indent=2, sort_keys=True) + "\n"
            )

    return {
        "pruned_files": pruned_files,
        "bytes_reclaimed": bytes_reclaimed,
        "kept_versions": sorted(keep),
        "removed_versions": removed_versions,
        "pinned_versions_preserved": sorted(pinned_versions),
        "active_version_preserved": active_preserved,
    }


def prune_version_bloat(
    store_dir: str | Path = ".ops/smartscripts",
    *,
    keep_latest: int = 1,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministically prune superseded ``.ops/smartscripts`` version bloat.

    Preserves the latest ``keep_latest`` versions, the active version (and its
    ``parent_version``), and any version marked ``pinned: true`` in its manifest
    or listed under ``pinned_versions`` in ``active.json``. Never deletes files
    by raw age without version/pin awareness.
    """
    return prune_old_script_versions(
        store_dir,
        keep_latest=keep_latest,
        dry_run=dry_run,
    )


def prune_old_script_versions(
    store_dir: str | Path,
    keep_latest: int = 3,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune old SmartScript ``vN.py`` / ``vN_script.py`` + ``vN.manifest.json`` pairs.

    Accepts either a single skill directory (containing versioned files directly)
    or a store root directory (containing skill subdirectories). Always preserves
    the currently active version (even when older than the latest ``keep_latest``
    versions), its ``parent_version`` when recorded, and the latest ``keep_latest``
    version pairs.

    Returns ``{pruned_files, bytes_reclaimed, kept_versions, removed_versions}``.
    """
    if isinstance(keep_latest, bool) or not isinstance(keep_latest, int):
        raise TypeError(f"keep_latest must be an int, got {type(keep_latest).__name__}")
    if keep_latest < 1:
        raise ValueError(f"keep_latest must be >= 1, got {keep_latest!r}")

    target_dir = _validate_store_path(store_dir, "store_dir")
    if not target_dir.is_dir() or target_dir.is_symlink():
        return {
            "pruned_files": [],
            "bytes_reclaimed": 0,
            "kept_versions": [],
            "removed_versions": [],
        }

    # Single skill directory mode when versioned files live directly under store_dir.
    if _collect_version_files(target_dir):
        active_data, _ = _read_json_dict_checked(target_dir / "active.json")
        return _prune_skill_dir_versions(
            target_dir,
            active_data,
            keep_latest=keep_latest,
            dry_run=dry_run,
        )

    all_pruned_files: list[str] = []
    total_bytes_reclaimed = 0
    kept_by_skill: dict[str, list[int]] = {}
    removed_by_skill: dict[str, list[int]] = {}
    try:
        entries = sorted(target_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {
            "pruned_files": [],
            "bytes_reclaimed": 0,
            "kept_versions": {},
            "removed_versions": {},
        }

    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name in _SKIP_DIR_NAMES or entry.name.startswith("."):
            continue
        active_data, _ = _read_json_dict_checked(entry / "active.json")
        report = _prune_skill_dir_versions(
            entry,
            active_data,
            keep_latest=keep_latest,
            dry_run=dry_run,
        )
        all_pruned_files.extend(report["pruned_files"])
        total_bytes_reclaimed += report["bytes_reclaimed"]
        if report["kept_versions"]:
            kept_by_skill[entry.name] = report["kept_versions"]
        if report["removed_versions"]:
            removed_by_skill[entry.name] = report["removed_versions"]

    return {
        "pruned_files": all_pruned_files,
        "bytes_reclaimed": total_bytes_reclaimed,
        "kept_versions": kept_by_skill,
        "removed_versions": removed_by_skill,
    }


def _prune_superseded_versions(
    skill_dir: Path,
    active_data: Mapping[str, Any] | None,
    *,
    retain_versions: int = 3,
    dry_run: bool = False,
) -> list[int]:
    """Prune obsolete superseded ``v<N>`` manifest/script pairs in ``skill_dir``.

    Always preserves the active version, its ``parent_version`` (if known), and
    the most recent ``retain_versions`` versions.
    """
    report = _prune_skill_dir_versions(
        skill_dir,
        active_data,
        keep_latest=retain_versions,
        dry_run=dry_run,
    )
    return list(report["removed_versions"])


def _reconcile_active_health(
    skill_dir: Path,
    active_data: Mapping[str, Any] | None,
    manifest_data: Mapping[str, Any] | None,
    *,
    dry_run: bool = False,
) -> bool:
    """Reconcile ``active.json`` health/status fields with health.json/manifest."""
    active_path = skill_dir / "active.json"
    if not active_path.is_file() or not isinstance(active_data, Mapping):
        return False
    health_data = _safe_read_json_dict(skill_dir / "health.json") or {}
    health_state = str(health_data.get("health_state") or "").strip().lower()
    health_status = str(health_data.get("skill_status") or health_data.get("status") or "").strip().lower()
    manifest_status = (
        str(manifest_data.get("skill_status") or manifest_data.get("status") or "").strip().lower()
        if isinstance(manifest_data, Mapping)
        else ""
    )
    active_state = str(active_data.get("health_state") or "").strip().lower()

    if (
        health_data.get("retired") is True
        or active_data.get("retired") is True
        or "retired" in {health_state, health_status, manifest_status, active_state}
    ):
        effective_state = "retired"
    elif (
        health_data.get("quarantined") is True
        or active_data.get("quarantined") is True
        or "quarantined" in {health_state, health_status, manifest_status, active_state}
    ):
        effective_state = "quarantined"
    elif (
        health_data.get("degraded") is True
        or (isinstance(manifest_data, Mapping) and manifest_data.get("degraded") is True)
        or health_state == "degraded"
    ):
        effective_state = "degraded"
    elif health_state == "cooling":
        effective_state = "cooling"
    else:
        effective_state = "healthy"

    updated = dict(active_data)
    sync_health_record_fields(updated, effective_state)
    if updated == dict(active_data):
        return False
    if not dry_run:
        _atomic_write_text(
            active_path, json.dumps(updated, indent=2, sort_keys=True) + "\n"
        )
    return True


def _compact_pending_notices(
    store_path: Path,
    *,
    retain_notices: int = 200,
    retain_acked_ids: int = 500,
    dry_run: bool = False,
) -> dict[str, int]:
    """Compact oversized ``pending_pre_invocation_notices.json`` by dropping acked/old entries."""
    notices_path = store_path / "pending_pre_invocation_notices.json"
    data, err = _read_json_dict_checked(notices_path)
    if err is not None or not isinstance(data, dict):
        return {"before_notices": 0, "after_notices": 0, "compacted": 0}
    raw_notices = data.get("notices")
    raw_acked = data.get("acked_ids")
    notices = list(raw_notices) if isinstance(raw_notices, list) else []
    acked = list(raw_acked) if isinstance(raw_acked, list) else []
    acked_set = {str(a) for a in acked}

    filtered = [
        n
        for n in notices
        if not (isinstance(n, Mapping) and str(n.get("id") or "") in acked_set)
    ]
    kept_notices = filtered[-max(1, retain_notices) :] if len(filtered) > retain_notices else filtered
    kept_acked = acked[-max(1, retain_acked_ids) :] if len(acked) > retain_acked_ids else acked

    changed = len(kept_notices) != len(notices) or len(kept_acked) != len(acked)
    if changed and not dry_run:
        updated = dict(data)
        updated["notices"] = kept_notices
        updated["acked_ids"] = kept_acked
        _atomic_write_text(
            notices_path, json.dumps(updated, indent=2, sort_keys=True) + "\n"
        )
    return {
        "before_notices": len(notices),
        "after_notices": len(kept_notices),
        "compacted": 1 if changed else 0,
    }


_STORE_INDEX_FILENAMES: frozenset[str] = frozenset(
    {
        "capability_index.json",
        "pending_pre_invocation_notices.json",
        "index.json",
    }
)
_SKILL_META_FILENAMES: frozenset[str] = frozenset(
    {
        "active.json",
        "health.json",
        "manifest.json",
        "receipt.json",
        "receipts.json",
    }
)


def _is_protected_cap_filename(name: str) -> bool:
    """Return True for store-level index/notice files or per-skill metadata files."""
    return name in _STORE_INDEX_FILENAMES or name in _SKILL_META_FILENAMES


def _enforce_max_total_files(
    store_path: Path,
    *,
    max_total_files: int,
    referenced_skill_ids: set[str],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministically prune oldest non-protected files until total files <= max_total_files."""
    all_files: list[Path] = []
    for root, dirs, files in os.walk(store_path):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if not (root_path / d).is_symlink())
        for fname in sorted(files):
            fpath = root_path / fname
            if not fpath.is_symlink():
                all_files.append(fpath)

    files_before = len(all_files)
    if files_before <= max_total_files:
        return {
            "files_before_cap": files_before,
            "files_after_cap": files_before,
            "cap_removed_count": 0,
            "max_total_files": max_total_files,
            "cap_removed_files": [],
        }

    protected_dirs: set[Path] = set()
    newest_version_files: set[Path] = set()
    try:
        entries = list(store_path.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name in _SKIP_DIR_NAMES or entry.name.startswith("."):
            protected_dirs.add(entry)
            continue
        active_data, _ = _read_json_dict_checked(entry / "active.json")
        manifest_data, _ = _load_primary_manifest_checked(entry)
        if (
            _is_pinned(manifest_data)
            or _is_pinned(active_data)
            or _is_active_entry(active_data)
            or entry.name in referenced_skill_ids
        ):
            protected_dirs.add(entry)
            continue
        version_map: dict[int, list[Path]] = {}
        try:
            children = list(entry.iterdir())
        except OSError:
            children = []
        for child in children:
            if not child.is_file():
                continue
            m = _VERSION_MANIFEST_RE.match(child.name) or _VERSION_SCRIPT_RE.match(child.name)
            if m:
                ver = int(m.group(1))
                version_map.setdefault(ver, []).append(child)
        if version_map:
            newest_ver = max(version_map)
            newest_version_files.update(version_map[newest_ver])

    evictable: list[tuple[int, str, Path]] = []
    for fpath in all_files:
        if _is_protected_cap_filename(fpath.name):
            continue
        if fpath in newest_version_files:
            continue
        if any(parent in protected_dirs for parent in fpath.parents):
            continue
        try:
            mtime_ns = fpath.stat().st_mtime_ns
        except OSError:
            continue
        evictable.append((mtime_ns, fpath.as_posix(), fpath))

    evictable.sort(key=lambda item: (item[0], item[1]))
    need_to_remove = files_before - max_total_files
    removed_files: list[str] = []
    for _mtime_ns, _posix, fpath in evictable:
        if len(removed_files) >= need_to_remove:
            break
        if not dry_run:
            try:
                fpath.unlink()
            except OSError:
                continue
        removed_files.append(str(fpath))

    return {
        "files_before_cap": files_before,
        "files_after_cap": files_before - len(removed_files),
        "cap_removed_count": len(removed_files),
        "max_total_files": max_total_files,
        "cap_removed_files": removed_files,
    }


def _count_store_files(store_path: Path) -> int:
    count = 0
    for root, dirs, files in os.walk(store_path):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
        for fname in files:
            if not (root_path / fname).is_symlink():
                count += 1
    return count


def _prune_dot_dir_stale_files(
    store_path: Path,
    *,
    max_canary_receipts: int = 2,
    max_migration_backups: int = 2,
    dry_run: bool = False,
) -> dict[str, int]:
    """Prune stale backup and excess canary receipt files inside store dot-dirs."""
    migration_backups_pruned = 0
    canary_receipts_pruned = 0

    for dirname, keep_n, counter_key in (
        (".migration_backups", max(0, int(max_migration_backups)), "migration"),
        (".canary_receipts", max(0, int(max_canary_receipts)), "canary"),
    ):
        dot_dir = store_path / dirname
        if not dot_dir.is_dir() or dot_dir.is_symlink():
            continue
        files: list[tuple[int, str, Path]] = []
        for root, dirs, filenames in os.walk(dot_dir):
            root_path = Path(root)
            dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
            for fname in filenames:
                fpath = root_path / fname
                if fpath.is_symlink():
                    continue
                try:
                    mtime_ns = fpath.stat().st_mtime_ns
                except OSError:
                    mtime_ns = 0
                files.append((mtime_ns, fpath.as_posix(), fpath))
        # Newest first; prune everything past keep_n.
        files.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _mtime_ns, _posix, fpath in files[keep_n:]:
            if not dry_run:
                try:
                    fpath.unlink()
                except OSError:
                    continue
            if counter_key == "migration":
                migration_backups_pruned += 1
            else:
                canary_receipts_pruned += 1

    return {
        "migration_backups_pruned": migration_backups_pruned,
        "canary_receipts_pruned": canary_receipts_pruned,
    }


def run_store_gc(
    store_dir: str | Path = ".ops/smartscripts",
    *,
    ttl_days: int = 14,
    dry_run: bool = False,
    repair_hashes: bool = True,
    remove_noise: bool = True,
    rebuild_index: bool = True,
    retain_versions: int = 1,
    keep_versions: int | None = None,
    retain_notices: int = 200,
    retain_acked_ids: int = 500,
    max_total_files: int | None = 199,
    max_canary_receipts: int = 2,
    max_migration_backups: int = 2,
    drift_baseline_samples: Sequence[Any] | None = None,
    drift_recent_samples: Sequence[Any] | None = None,
    check_effectiveness_drift: bool = False,
) -> dict[str, Any]:
    """Garbage-collect noise/stale SmartScript dirs and repair missing manifest seals."""
    t0 = time.perf_counter()
    store_path = _validate_store_path(store_dir, "store_dir")
    if isinstance(ttl_days, bool) or not isinstance(ttl_days, (int, float)):
        raise TypeError(f"ttl_days must be an int or float, got {type(ttl_days).__name__}")
    if not math.isfinite(ttl_days) or ttl_days < 0:
        raise ValueError(f"ttl_days must be finite and non-negative, got {ttl_days!r}")
    if keep_versions is not None:
        if isinstance(keep_versions, bool) or not isinstance(keep_versions, int):
            raise TypeError(
                f"keep_versions must be an int, got {type(keep_versions).__name__}"
            )
        if keep_versions < 1:
            raise ValueError(f"keep_versions must be >= 1, got {keep_versions!r}")
        retain_versions = keep_versions
    now_utc = datetime.now(timezone.utc)

    noise_removed: list[dict[str, Any]] = []
    ttl_removed: list[dict[str, Any]] = []
    hashes_repaired: list[dict[str, Any]] = []
    versions_pruned: list[dict[str, Any]] = []
    pruned_files: list[str] = []
    bytes_reclaimed = 0
    kept_versions: dict[str, list[int]] = {}
    health_reconciled: list[str] = []
    tampered: list[dict[str, Any]] = []
    skipped_non_skill: list[str] = []
    errors: list[dict[str, Any]] = []
    scanned_count = 0
    index_rebuilt = False
    notices_compacted: dict[str, int] = {"before_notices": 0, "after_notices": 0, "compacted": 0}

    if not store_path.exists():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "store_dir": str(store_dir),
            "scanned_count": 0,
            "noise_removed": noise_removed,
            "ttl_removed": ttl_removed,
            "hashes_repaired": hashes_repaired,
            "tampered": tampered,
            "skipped_non_skill": skipped_non_skill,
            "index_rebuilt": False,
            "errors": errors,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    try:
        entries = sorted(store_path.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        errors.append({"store_dir": str(store_dir), "error": f"failed to list store_dir: {exc}"})
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "store_dir": str(store_dir),
            "scanned_count": 0,
            "noise_removed": noise_removed,
            "ttl_removed": ttl_removed,
            "hashes_repaired": hashes_repaired,
            "tampered": tampered,
            "skipped_non_skill": skipped_non_skill,
            "index_rebuilt": False,
            "errors": errors,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    index_path = store_path / "capability_index.json"
    index_data, index_err = _read_json_dict_checked(index_path)
    referenced_skill_ids = _extract_referenced_skill_ids(index_data)
    allow_eviction = index_err is None
    total_files_before = _count_store_files(store_path)
    if index_err is not None:
        errors.append(
            {
                "store_dir": str(store_dir),
                "path": str(index_path),
                "error": index_err,
                "reason": "fail_closed_corrupt_index",
            }
        )

    for entry in entries:
        if entry.is_symlink():
            skipped_non_skill.append(entry.name)
            continue
        if not entry.is_dir():
            continue
        if entry.name in _SKIP_DIR_NAMES or entry.name.startswith("."):
            skipped_non_skill.append(entry.name)
            continue

        scanned_count += 1
        active_data, active_err = _read_json_dict_checked(entry / "active.json")
        if active_err is not None:
            errors.append(
                {
                    "skill_id": entry.name,
                    "path": str(entry / "active.json"),
                    "error": active_err,
                    "reason": "fail_closed_unreadable_metadata",
                }
            )
            continue

        manifest_data, manifest_err = _load_primary_manifest_checked(entry)
        if manifest_err is not None:
            errors.append(
                {
                    "skill_id": entry.name,
                    "path": str(entry),
                    "error": manifest_err,
                    "reason": "fail_closed_unreadable_metadata",
                }
            )
            continue

        is_protected = (
            _is_pinned(manifest_data)
            or _is_pinned(active_data)
            or _is_active_entry(active_data)
            or entry.name in referenced_skill_ids
            or _has_receipts(entry)
        )

        if allow_eviction and remove_noise:
            is_noise, noise_reason = is_noise_skill_id(
                entry.name, manifest_data, active_data=active_data
            )
            if is_noise and not is_protected:
                if not dry_run:
                    try:
                        shutil.rmtree(entry)
                    except OSError as exc:
                        errors.append(
                            {
                                "skill_id": entry.name,
                                "path": str(entry),
                                "error": f"failed to remove noise dir: {exc}",
                            }
                        )
                        continue
                noise_removed.append(
                    {
                        "skill_id": entry.name,
                        "reason": noise_reason or "noise_fragment",
                    }
                )
                continue

        if (
            allow_eviction
            and _is_ephemeral_unverified(entry.name, manifest_data)
            and not is_protected
        ):
            age_days = _compute_dir_age_days(entry, manifest_data, now_utc)
            if age_days > float(ttl_days):
                if not dry_run:
                    try:
                        shutil.rmtree(entry)
                    except OSError as exc:
                        errors.append(
                            {
                                "skill_id": entry.name,
                                "path": str(entry),
                                "error": f"failed to remove expired dir: {exc}",
                            }
                        )
                        continue
                ttl_removed.append(
                    {
                        "skill_id": entry.name,
                        "age_days": round(age_days, 2),
                        "reason": f"ttl_expired>{ttl_days}d",
                    }
                )
                continue

        if repair_hashes:
            repair_report = repair_manifest_integrity(entry, dry_run=dry_run)
            for item in repair_report["repaired"]:
                hashes_repaired.append(
                    {
                        "skill_id": item["skill_id"],
                        "version": item["version"],
                        "path": item["path"],
                    }
                )
            tampered.extend(repair_report["tampered"])
            errors.extend(repair_report["errors"])

        gc_report = prune_old_script_versions(
            entry, keep_latest=retain_versions, dry_run=dry_run
        )
        pruned_files.extend(gc_report["pruned_files"])
        bytes_reclaimed += gc_report["bytes_reclaimed"]
        if gc_report["kept_versions"]:
            kept_versions[entry.name] = list(gc_report["kept_versions"])
        pruned = list(gc_report["removed_versions"])
        if pruned:
            versions_pruned.append({"skill_id": entry.name, "removed_versions": pruned})
            if not dry_run:
                active_data, _ = _read_json_dict_checked(entry / "active.json")

        if _reconcile_active_health(entry, active_data, manifest_data, dry_run=dry_run):
            health_reconciled.append(entry.name)

    dot_dir_prune: dict[str, int] = {
        "migration_backups_pruned": 0,
        "canary_receipts_pruned": 0,
    }
    if allow_eviction:
        dot_dir_prune = _prune_dot_dir_stale_files(
            store_path,
            max_canary_receipts=max_canary_receipts,
            max_migration_backups=max_migration_backups,
            dry_run=dry_run,
        )

    notices_compacted = _compact_pending_notices(
        store_path,
        retain_notices=retain_notices,
        retain_acked_ids=retain_acked_ids,
        dry_run=dry_run,
    )

    if allow_eviction and max_total_files is not None and max_total_files >= 0:
        est_remaining = (
            total_files_before
            - len(pruned_files)
            - dot_dir_prune["migration_backups_pruned"]
            - dot_dir_prune["canary_receipts_pruned"]
        )
        for tighter in (2, 1):
            if est_remaining <= max_total_files:
                break
            if tighter >= retain_versions:
                continue
            for entry in entries:
                if est_remaining <= max_total_files:
                    break
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.name in _SKIP_DIR_NAMES or entry.name.startswith("."):
                    continue
                active_data, active_err = _read_json_dict_checked(entry / "active.json")
                if active_err is not None:
                    continue
                gc_report = prune_old_script_versions(
                    entry, keep_latest=tighter, dry_run=dry_run
                )
                newly_pruned = [p for p in gc_report["pruned_files"] if p not in pruned_files]
                if newly_pruned:
                    pruned_files.extend(newly_pruned)
                    bytes_reclaimed += gc_report["bytes_reclaimed"]
                    est_remaining -= len(newly_pruned)
                    if gc_report["kept_versions"]:
                        kept_versions[entry.name] = list(gc_report["kept_versions"])
                    pruned = list(gc_report["removed_versions"])
                    if pruned:
                        versions_pruned.append({"skill_id": entry.name, "removed_versions": pruned})

    cap_report: dict[str, Any] = {
        "files_before_cap": 0,
        "files_after_cap": 0,
        "cap_removed_count": 0,
        "max_total_files": max_total_files,
        "cap_removed_files": [],
    }
    if allow_eviction and max_total_files is not None and max_total_files >= 0:
        cap_report = _enforce_max_total_files(
            store_path,
            max_total_files=int(max_total_files),
            referenced_skill_ids=referenced_skill_ids,
            dry_run=dry_run,
        )

    total_files_after = (
        max(
            0,
            total_files_before
            - len(pruned_files)
            - dot_dir_prune["migration_backups_pruned"]
            - dot_dir_prune["canary_receipts_pruned"]
            - cap_report["cap_removed_count"],
        )
        if dry_run
        else _count_store_files(store_path)
    )

    index_stale = isinstance(index_data, Mapping) and index_data.get("stale") is True
    changed = bool(
        noise_removed
        or ttl_removed
        or hashes_repaired
        or versions_pruned
        or health_reconciled
        or dot_dir_prune["migration_backups_pruned"]
        or dot_dir_prune["canary_receipts_pruned"]
        or cap_report["cap_removed_count"]
        or index_stale
    )
    if rebuild_index and not dry_run and (changed or not index_path.is_file() or index_err is not None):
        try:
            from fractalpus.smartscripts.compiler import refresh_capability_index

            refresh_capability_index(store_path)
            index_rebuilt = True
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            errors.append(
                {
                    "store_dir": str(store_dir),
                    "error": f"failed to rebuild capability_index.json: {exc}",
                }
            )

    effectiveness_drift: dict[str, Any] | None = None
    if drift_baseline_samples is not None or drift_recent_samples is not None:
        drift_report = evaluate_effectiveness_drift(
            drift_baseline_samples if drift_baseline_samples is not None else (),
            drift_recent_samples if drift_recent_samples is not None else (),
        )
        effectiveness_drift = drift_report.to_dict()
    elif check_effectiveness_drift:
        loaded_baseline, loaded_recent, load_errors = load_drift_samples_from_store(store_path)
        if load_errors:
            effectiveness_drift = {
                "drifted": False,
                "status": STATUS_INVALID_INPUT,
                "affected_pack_ids": [],
                "workspace_deltas": {},
                "recommended_action": "none",
                "reasons": list(load_errors),
                "invalid_sample_count": len(load_errors),
                "baseline_sample_count": len(loaded_baseline),
                "recent_sample_count": len(loaded_recent),
            }
        else:
            effectiveness_drift = evaluate_effectiveness_drift(
                loaded_baseline, loaded_recent
            ).to_dict()

    result: dict[str, Any] = {
        "ok": len(errors) == 0,
        "dry_run": bool(dry_run),
        "store_dir": str(store_dir),
        "scanned_count": scanned_count,
        "noise_removed": noise_removed,
        "ttl_removed": ttl_removed,
        "hashes_repaired": hashes_repaired,
        "versions_pruned": versions_pruned,
        "pruned_files": pruned_files,
        "bytes_reclaimed": bytes_reclaimed,
        "kept_versions": kept_versions,
        "health_reconciled": health_reconciled,
        "notices_compacted": notices_compacted,
        "files_before_cap": cap_report["files_before_cap"],
        "files_after_cap": cap_report["files_after_cap"],
        "cap_removed_count": cap_report["cap_removed_count"],
        "max_total_files": cap_report["max_total_files"],
        "migration_backups_pruned": dot_dir_prune["migration_backups_pruned"],
        "canary_receipts_pruned": dot_dir_prune["canary_receipts_pruned"],
        "total_files_before": total_files_before,
        "total_files_after": total_files_after,
        "tampered": tampered,
        "skipped_non_skill": skipped_non_skill,
        "index_rebuilt": index_rebuilt,
        "errors": errors,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    if effectiveness_drift is not None:
        result["effectiveness_drift"] = effectiveness_drift
    return result
