"""Closed-Loop SmartScript Drift Auto-Recompiler (CR-2).

Detects drift in compiled SmartScript v2 packs across three explicit classes:
- ``exit_code_mismatch``: shadow execution exit code differs from expected.
- ``missing_target_symbol``: referenced Python module/callable, CLI executable,
  or script path can no longer be resolved.
- ``schema_or_sha_drift``: manifest schema version mismatch or SHA-256 digest
  mismatch against compiled script / manifest / ``active.json``.

Recompiles drifted packs inside an isolated staging directory (never mutating
the active pack directory in place), verifies 100% shadow parity, promotes
atomically with backup + automatic rollback on any swap or post-swap integrity
failure, and emits versioned JSONL receipts.

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    _atomic_write_text,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.drift_canary_recompiler import (
    evaluate_drift_canary_promotion,
)
from fractalpus.smartscripts.recorder import atomic_append_jsonl
from fractalpus.smartscripts.self_healing_recompiler import (
    FixtureCheck,
    RepairSynthesizer,
    synthesize_repair_candidate,
    verify_repair_candidate,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_COMPILER_ABI",
    "DEFAULT_SCHEMA_VERSION",
    "DRIFT_EXIT_CODE_MISMATCH",
    "DRIFT_MISSING_TARGET_SYMBOL",
    "DRIFT_RECOMPILE_RECEIPTS_FILENAME",
    "DRIFT_SCHEMA_OR_SHA_DRIFT",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "SUPPORTED_SMARTSCRIPT_V2_SCHEMAS",
    "VALID_DRIFT_KINDS",
    "VALID_PROVENANCES",
    "CandidatePack",
    "DriftFinding",
    "PackDriftReport",
    "RecompileOutcome",
    "ShadowParityResult",
    "auto_recompile_drifted_packs",
    "detect_pack_drift",
    "recompile_drifted_pack",
    "scan_drifted_packs",
    "shadow_verify_candidate",
    "synthesize_candidate_pack",
]

DRIFT_EXIT_CODE_MISMATCH = "exit_code_mismatch"
DRIFT_MISSING_TARGET_SYMBOL = "missing_target_symbol"
DRIFT_SCHEMA_OR_SHA_DRIFT = "schema_or_sha_drift"
DRIFT_RECOMPILE_RECEIPTS_FILENAME = "drift_recompile_receipts.jsonl"
_DRIFT_COOLDOWN_FILENAME = ".drift_cooldown.json"
_MAX_NON_CONVERGING_RETRIES = 2


def _error_signature(drift_kinds: Sequence[str], error: str) -> str:
    """Return a deterministic digest representing a drift/error failure signature."""
    norm_kinds = ",".join(sorted({str(k).strip() for k in drift_kinds if str(k).strip()}))
    norm_err = " ".join(str(error or "").strip().split())[:240]
    raw = f"{norm_kinds}|{norm_err}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def _tail_text(value: Any, *, limit: int = 1000) -> str:
    """Return a bounded UTF-8 text tail for subprocess stdout/stderr capture."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def _compute_pack_content_hash(skill_dir: Path, drift_kinds: Sequence[str]) -> str:
    """Compute a deterministic content hash for a pack's current manifest/script state."""
    hasher = hashlib.sha256()
    hasher.update(",".join(sorted(drift_kinds)).encode("utf-8"))
    if skill_dir.is_dir():
        for name in ("active.json", "manifest.json"):
            p = skill_dir / name
            if p.is_file():
                try:
                    hasher.update(name.encode("utf-8"))
                    hasher.update(p.read_bytes())
                except OSError:
                    pass
        try:
            for child in sorted(skill_dir.iterdir(), key=lambda c: c.name):
                if child.is_file() and (
                    _VERSION_MANIFEST_RE.match(child.name) or child.suffix == ".py"
                ):
                    hasher.update(child.name.encode("utf-8"))
                    hasher.update(child.read_bytes())
        except OSError:
            pass
    return hasher.hexdigest()


def _load_drift_cooldown(skill_dir: Path) -> dict[str, Any]:
    path = skill_dir / _DRIFT_COOLDOWN_FILENAME
    if not path.is_file():
        return {}
    data, _err = _read_json_dict(path)
    return data if isinstance(data, dict) else {}


def _compute_source_mtime_ns(skill_dir: Path) -> int:
    """Return the latest mtime_ns among manifest/script files inside ``skill_dir``."""
    latest = 0
    if not skill_dir.is_dir():
        return latest
    try:
        for child in skill_dir.iterdir():
            if child.is_file() and (
                child.name in {"active.json", "manifest.json"}
                or _VERSION_MANIFEST_RE.match(child.name)
                or child.suffix == ".py"
            ):
                try:
                    mtime_ns = child.stat().st_mtime_ns
                except OSError:
                    continue
                latest = max(latest, mtime_ns)
    except OSError:
        return latest
    return latest


def _save_drift_cooldown(
    skill_dir: Path,
    *,
    content_hash: str,
    error: str,
    cooldown_s: float,
    now_ts: float,
    stdout_tail: str = "",
    stderr_tail: str = "",
    drift_kinds: Sequence[str] = (),
    max_cooldown_s: float = 86400.0,
    circuit_breaker_threshold: int = 1,
    error_signature: str = "",
    non_converging: bool = False,
) -> dict[str, Any]:
    if cooldown_s <= 0.0 or not skill_dir.is_dir():
        return {}
    prev = _load_drift_cooldown(skill_dir)
    normalized_kinds = sorted(set(drift_kinds))
    eff_error_sig = error_signature or _error_signature(normalized_kinds, error)
    same_hash = str(prev.get("content_hash") or "") == content_hash
    prev_error_sig = str(prev.get("error_signature") or "")
    same_error_sig = bool(eff_error_sig and prev_error_sig and prev_error_sig == eff_error_sig)
    prev_attempts = prev.get("attempt_count")
    has_prev_attempts = (
        isinstance(prev_attempts, int)
        and not isinstance(prev_attempts, bool)
        and prev_attempts >= 0
    )
    attempt_count = (
        int(prev_attempts) + 1
        if (same_hash or same_error_sig) and has_prev_attempts
        else 1
    )
    prev_non_conv = prev.get("non_converging_attempts")
    has_prev_non_conv = (
        isinstance(prev_non_conv, int)
        and not isinstance(prev_non_conv, bool)
        and prev_non_conv >= 0
    )
    non_converging_attempts = (
        (int(prev_non_conv) + 1 if (same_hash or same_error_sig) and has_prev_non_conv else 1)
        if non_converging
        else (int(prev_non_conv) if same_hash and has_prev_non_conv else 0)
    )
    effective_cooldown_s = min(
        float(max_cooldown_s),
        float(cooldown_s) * (2 ** max(0, attempt_count - 1)),
    )
    bounded_threshold = min(int(circuit_breaker_threshold), _MAX_NON_CONVERGING_RETRIES)
    missing_sym_open = (
        DRIFT_MISSING_TARGET_SYMBOL in normalized_kinds
        and attempt_count >= circuit_breaker_threshold
    )
    convergence_open = (
        (same_error_sig and attempt_count >= _MAX_NON_CONVERGING_RETRIES)
        or (non_converging and non_converging_attempts >= bounded_threshold)
    )
    circuit_open = missing_sym_open or convergence_open
    if missing_sym_open:
        circuit_reason = f"{DRIFT_MISSING_TARGET_SYMBOL} after {attempt_count} attempts"
    elif convergence_open:
        circuit_reason = (
            f"non_converging_drift ({','.join(normalized_kinds) or 'unknown'}) "
            f"after {max(attempt_count, non_converging_attempts)} attempts"
        )
    else:
        circuit_reason = ""
    payload = {
        "content_hash": content_hash,
        "error_signature": eff_error_sig,
        "source_mtime_ns": _compute_source_mtime_ns(skill_dir),
        "last_attempt_ts": now_ts,
        "cooldown_until_ts": now_ts + effective_cooldown_s,
        "effective_cooldown_s": effective_cooldown_s,
        "attempt_count": attempt_count,
        "non_converging_attempts": non_converging_attempts,
        "drift_kinds": normalized_kinds,
        "circuit_open": circuit_open,
        "circuit_reason": circuit_reason,
        "last_error": _tail_text(error, limit=500),
        "stdout_tail": _tail_text(stdout_tail),
        "stderr_tail": _tail_text(stderr_tail),
    }
    _atomic_write_text(
        skill_dir / _DRIFT_COOLDOWN_FILENAME,
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )
    return payload


def _clear_drift_cooldown(skill_dir: Path) -> None:
    path = skill_dir / _DRIFT_COOLDOWN_FILENAME
    if path.is_file():
        try:
            path.unlink()
        except OSError:
            pass

PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN = "dry_run"
PROVENANCE_SYNTHETIC = "synthetic_test"

VALID_PROVENANCES: frozenset[str] = frozenset(
    {PROVENANCE_LIVE, PROVENANCE_DRY_RUN, PROVENANCE_SYNTHETIC}
)
VALID_DRIFT_KINDS: frozenset[str] = frozenset(
    {
        DRIFT_EXIT_CODE_MISMATCH,
        DRIFT_MISSING_TARGET_SYMBOL,
        DRIFT_SCHEMA_OR_SHA_DRIFT,
    }
)
SUPPORTED_SMARTSCRIPT_V2_SCHEMAS: frozenset[str] = frozenset(
    {"2.0", "2.1", "smartscript.v2", "smartscripts.v2"}
)
DEFAULT_SCHEMA_VERSION = "2.1"
DEFAULT_COMPILER_ABI = "smartscripts.v2"

_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_PYTHON_BIN_NAMES = frozenset({"python", "python3", "python.exe", "python3.exe"})


@dataclass(frozen=True)
class DriftFinding:
    """Single classified drift observation inside a compiled SmartScript pack."""

    skill_id: str
    drift_kind: str
    detail: str
    step_index: int | None = None
    expected: Any = None
    actual: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "drift_kind": self.drift_kind,
            "detail": self.detail,
            "step_index": self.step_index,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class PackDriftReport:
    """Drift inspection result for a single SmartScript pack directory."""

    skill_id: str
    pack_dir: str
    active_version: int | None
    drifted: bool
    drift_kinds: list[str]
    findings: list[DriftFinding]
    manifest_path: str | None = None
    script_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "pack_dir": self.pack_dir,
            "active_version": self.active_version,
            "drifted": self.drifted,
            "drift_kinds": list(self.drift_kinds),
            "findings": [f.to_dict() for f in self.findings],
            "manifest_path": self.manifest_path,
            "script_path": self.script_path,
        }


@dataclass(frozen=True)
class ShadowParityResult:
    """Result of shadow-verifying a candidate SmartScript pack."""

    passed: bool
    mismatches: list[str] = field(default_factory=list)
    exit_code: int | None = None
    expected_exit_code: int | None = None
    sha256_verified: bool = False
    script_sha256: str = ""
    manifest_sha256: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "mismatches": list(self.mismatches),
            "exit_code": self.exit_code,
            "expected_exit_code": self.expected_exit_code,
            "sha256_verified": bool(self.sha256_verified),
            "script_sha256": self.script_sha256,
            "manifest_sha256": self.manifest_sha256,
            "details": copy.deepcopy(self.details),
        }


@dataclass
class CandidatePack:
    """Freshly synthesized SmartScript candidate residing in an isolated staging dir."""

    skill_id: str
    version: int
    staging_dir: Path
    manifest_path: Path
    script_path: Path
    manifest: SmartScriptManifest
    script_sha256: str
    manifest_sha256: str
    source_dir: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "staging_dir": str(self.staging_dir),
            "manifest_path": str(self.manifest_path),
            "script_path": str(self.script_path),
            "script_sha256": self.script_sha256,
            "manifest_sha256": self.manifest_sha256,
            "source_dir": str(self.source_dir),
        }


@dataclass(frozen=True)
class RecompileOutcome:
    """Structured outcome of attempting to recompile and promote a drifted pack."""

    skill_id: str
    drift_kinds: list[str]
    candidate_sha256: str
    candidate_version: int | None
    shadow_parity: ShadowParityResult
    promoted: bool
    rolled_back: bool
    dry_run: bool = False
    provenance: str = PROVENANCE_LIVE
    error: str = ""
    receipt_path: str | None = None
    backup_dir: str | None = None
    skipped_quarantined: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "drift_kinds": list(self.drift_kinds),
            "candidate_sha256": self.candidate_sha256,
            "candidate_version": self.candidate_version,
            "shadow_parity": self.shadow_parity.to_dict(),
            "promoted": bool(self.promoted),
            "rolled_back": bool(self.rolled_back),
            "dry_run": bool(self.dry_run),
            "provenance": self.provenance,
            "error": self.error,
            "receipt_path": self.receipt_path,
            "backup_dir": self.backup_dir,
            "skipped_quarantined": bool(self.skipped_quarantined),
        }


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, f"expected JSON object in {path.name}, got {type(data).__name__}"
    return data, ""


def _resolve_active_pack_paths(
    pack_dir: Path,
) -> tuple[dict[str, Any] | None, int | None, Path | None, Path | None, str]:
    """Locate ``active.json``, active manifest path, and active script path."""
    active_data: dict[str, Any] | None = None
    active_path = pack_dir / "active.json"
    if active_path.is_file():
        active_data, active_err = _read_json_dict(active_path)
        if active_data is None:
            return None, None, None, None, f"invalid active.json: {active_err}"

    version_files: dict[int, Path] = {}
    try:
        children = list(pack_dir.iterdir())
    except OSError as exc:
        return active_data, None, None, None, f"unable to list pack directory: {exc}"

    for child in children:
        if child.is_file():
            m = _VERSION_MANIFEST_RE.match(child.name)
            if m:
                version_files[int(m.group(1))] = child

    raw_ver = active_data.get("active_version") if isinstance(active_data, dict) else None
    active_version = raw_ver if type(raw_ver) is int else None

    manifest_path: Path | None = None
    if active_version is not None and active_version in version_files:
        manifest_path = version_files[active_version]
    elif version_files:
        max_ver = max(version_files)
        manifest_path = version_files[max_ver]
        if active_version is None:
            active_version = max_ver
    elif (pack_dir / "manifest.json").is_file():
        manifest_path = pack_dir / "manifest.json"
    else:
        return active_data, active_version, None, None, ""

    script_path: Path | None = None
    if manifest_path is not None:
        m_data, _ = _read_json_dict(manifest_path)
        if isinstance(m_data, dict):
            sf = m_data.get("script_filename")
            if isinstance(sf, str) and sf.strip():
                candidate_script = pack_dir / sf.strip()
                try:
                    resolved_pack = pack_dir.resolve()
                    resolved_script = candidate_script.resolve()
                except (OSError, ValueError) as exc:
                    return (
                        active_data,
                        active_version,
                        manifest_path,
                        None,
                        f"failed to resolve script_filename {sf!r}: {exc}",
                    )
                if candidate_script.is_symlink() or not resolved_script.is_relative_to(
                    resolved_pack
                ):
                    return (
                        active_data,
                        active_version,
                        manifest_path,
                        None,
                        f"script_filename escapes pack_dir or is a symlink: {sf!r}",
                    )
                script_path = candidate_script
        if script_path is None and active_version is not None:
            candidate_py = pack_dir / f"v{active_version}.py"
            if candidate_py.is_file() and not candidate_py.is_symlink():
                script_path = candidate_py

    return active_data, active_version, manifest_path, script_path, ""


def _has_compiled_pack_artifacts(pack_dir: Path) -> bool:
    if (pack_dir / "manifest.json").is_file():
        return True
    try:
        for child in pack_dir.iterdir():
            if child.is_file() and _VERSION_MANIFEST_RE.match(child.name):
                return True
    except OSError:
        return False
    return False


def _resolve_python_target(
    target: str,
    *,
    repo_root: Path | None = None,
) -> tuple[bool, str]:
    """Verify that a ``module:callable`` or ``module.callable`` target exists."""
    cleaned = target.strip()
    if not cleaned:
        return False, "empty python_callable target"

    if ":" in cleaned:
        mod_name, attr_path = cleaned.split(":", 1)
    elif "." in cleaned:
        mod_name, attr_path = cleaned.rsplit(".", 1)
    else:
        # Bare module name.
        mod_name, attr_path = cleaned, ""

    mod_name = mod_name.strip()
    attr_path = attr_path.strip()
    if not mod_name:
        return False, f"invalid python_callable target {target!r}: missing module name"

    added_path: str | None = None
    repo_str = str(repo_root.resolve()) if repo_root is not None else None
    if repo_str is not None and repo_str not in sys.path:
        sys.path.insert(0, repo_str)
        added_path = repo_str

    try:
        try:
            spec = importlib.util.find_spec(mod_name)
        except (ImportError, ModuleNotFoundError, ValueError):
            spec = None
        if spec is None:
            return False, f"module {mod_name!r} not found"

        if not attr_path:
            return True, "ok"

        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:  # noqa: BLE001
            return False, f"failed to import module {mod_name!r}: {exc}"

        obj: Any = mod
        for part in attr_path.split("."):
            if not hasattr(obj, part):
                return (
                    False,
                    f"symbol {attr_path!r} not found on module {mod_name!r}",
                )
            obj = getattr(obj, part)
        return True, "ok"
    finally:
        if added_path is not None:
            try:
                sys.path.remove(added_path)
            except ValueError:
                pass


def _check_step_target_symbol(
    step: Any,
    *,
    repo_root: Path | None = None,
) -> tuple[bool, str]:
    """Check whether a SmartScriptStep's target symbol/module/command exists."""
    step_kind = str(getattr(step, "step_kind", "")).strip()
    params = getattr(step, "params", {}) or {}
    action = str(getattr(step, "action", "")).strip()

    if step_kind == "python_callable":
        explicit_mod = params.get("module")
        explicit_fn = params.get("callable") or params.get("function") or params.get("symbol")
        if isinstance(explicit_mod, str) and explicit_mod.strip():
            target = (
                f"{explicit_mod.strip()}:{explicit_fn.strip()}"
                if isinstance(explicit_fn, str) and explicit_fn.strip()
                else explicit_mod.strip()
            )
        else:
            raw_target = params.get("target") or action
            target = str(raw_target).strip() if raw_target is not None else ""
        return _resolve_python_target(target, repo_root=repo_root)

    if step_kind == "shell":
        argv = params.get("argv")
        if not isinstance(argv, list) or not argv:
            return True, "ok"
        exe = str(argv[0]).strip()
        if not exe:
            return False, "empty shell executable"

        exe_name = Path(exe).name.lower()
        if exe_name in _PYTHON_BIN_NAMES and len(argv) >= 2:
            sub = str(argv[1]).strip()
            if sub == "-m" and len(argv) >= 3:
                mod_name = str(argv[2]).strip()
                ok, reason = _resolve_python_target(mod_name, repo_root=repo_root)
                if not ok:
                    return False, f"python -m target missing: {reason}"
                return True, "ok"
            if sub.endswith(".py"):
                script_candidate = Path(sub)
                if not script_candidate.is_absolute() and repo_root is not None:
                    script_candidate = repo_root / script_candidate
                if not script_candidate.is_file():
                    return False, f"referenced Python script not found: {sub}"
                return True, "ok"

        # Explicit path to an executable or script.
        if "/" in exe or "\\" in exe or exe.endswith((".py", ".sh", ".ps1")):
            p = Path(exe)
            if not p.is_absolute() and repo_root is not None:
                p = repo_root / p
            if not p.is_file():
                return False, f"referenced script path not found: {exe}"
            return True, "ok"

        if shutil.which(exe) is None:
            return False, f"CLI executable not found on PATH: {exe}"

    return True, "ok"


def _normalize_runner_result(
    raw: Any,
    *,
    default_expected_exit: int = 0,
) -> tuple[int | None, str]:
    """Normalize a ``shadow_runner`` return value to ``(exit_code, detail)``."""
    if isinstance(raw, bool):
        return (default_expected_exit if raw else 1), ("ok" if raw else "runner returned False")
    if isinstance(raw, int):
        return raw, ""
    if isinstance(raw, tuple) and len(raw) >= 1 and type(raw[0]) is int:
        detail = str(raw[1]) if len(raw) >= 2 else ""
        return raw[0], detail
    if isinstance(raw, dict):
        code = raw.get("exit_code")
        if type(code) is int:
            return code, str(raw.get("detail") or raw.get("stderr") or raw.get("error") or "")
        if raw.get("passed") is True:
            return default_expected_exit, ""
        return 1, str(raw.get("error") or "runner reported failure")
    return 1, f"unexpected shadow_runner return type: {type(raw).__name__}"


def _validate_timeout_s(timeout_s: float) -> float:
    """Validate that a timeout value is a finite positive non-bool number."""
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise TypeError(f"timeout_s must be a finite positive number, got {timeout_s!r}")
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"timeout_s must be a finite positive number, got {timeout_s!r}")
    return val


def _validate_expected_exit_code(expected_exit_code: int) -> int:
    """Validate that expected_exit_code is an exact non-bool int."""
    if isinstance(expected_exit_code, bool) or not isinstance(expected_exit_code, int):
        raise TypeError(
            f"expected_exit_code must be an exact non-bool int, got {expected_exit_code!r}"
        )
    return expected_exit_code


def _validate_target_version(target_version: int | None) -> int | None:
    """Validate that target_version, if provided, is an exact non-bool int >= 1."""
    if target_version is None:
        return None
    if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1:
        raise ValueError(
            f"target_version must be an exact non-bool int >= 1, got {target_version!r}"
        )
    return target_version


def detect_pack_drift(
    skill_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    check_exit_code: bool = False,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    expected_exit_code: int = 0,
    timeout_s: float = 30.0,
) -> PackDriftReport:
    """Inspect a compiled SmartScript v2 pack and classify any drift."""
    timeout_s = _validate_timeout_s(timeout_s)
    expected_exit_code = _validate_expected_exit_code(expected_exit_code)
    pack_dir = Path(skill_dir)
    resolved_repo = Path(repo_root) if repo_root is not None else None
    skill_id = pack_dir.name
    findings: list[DriftFinding] = []

    if not pack_dir.is_dir():
        return PackDriftReport(
            skill_id=skill_id,
            pack_dir=str(pack_dir),
            active_version=None,
            drifted=False,
            drift_kinds=[],
            findings=[],
        )

    active_data, active_version, manifest_path, script_path, resolve_err = (
        _resolve_active_pack_paths(pack_dir)
    )
    if resolve_err:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=resolve_err,
            )
        )
        return PackDriftReport(
            skill_id=skill_id,
            pack_dir=str(pack_dir),
            active_version=active_version,
            drifted=True,
            drift_kinds=[DRIFT_SCHEMA_OR_SHA_DRIFT],
            findings=findings,
            manifest_path=str(manifest_path) if manifest_path else None,
            script_path=str(script_path) if script_path else None,
        )

    if manifest_path is None:
        return PackDriftReport(
            skill_id=skill_id,
            pack_dir=str(pack_dir),
            active_version=active_version,
            drifted=False,
            drift_kinds=[],
            findings=[],
        )

    manifest_raw, read_err = _read_json_dict(manifest_path)
    if manifest_raw is None:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=f"failed to parse manifest {manifest_path.name}: {read_err}",
            )
        )
        return PackDriftReport(
            skill_id=skill_id,
            pack_dir=str(pack_dir),
            active_version=active_version,
            drifted=True,
            drift_kinds=[DRIFT_SCHEMA_OR_SHA_DRIFT],
            findings=findings,
            manifest_path=str(manifest_path),
            script_path=str(script_path) if script_path else None,
        )

    try:
        manifest = SmartScriptManifest.from_dict(manifest_raw)
    except Exception as exc:  # noqa: BLE001
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=f"invalid SmartScriptManifest structure: {exc}",
            )
        )
        return PackDriftReport(
            skill_id=skill_id,
            pack_dir=str(pack_dir),
            active_version=active_version,
            drifted=True,
            drift_kinds=[DRIFT_SCHEMA_OR_SHA_DRIFT],
            findings=findings,
            manifest_path=str(manifest_path),
            script_path=str(script_path) if script_path else None,
        )

    skill_id = manifest.skill_id or skill_id

    # 1. Schema version & SHA-256 drift checks.
    if manifest.schema_version not in SUPPORTED_SMARTSCRIPT_V2_SCHEMAS:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=(
                    f"unsupported schema_version {manifest.schema_version!r}; "
                    f"expected one of {sorted(SUPPORTED_SMARTSCRIPT_V2_SCHEMAS)}"
                ),
                expected=DEFAULT_SCHEMA_VERSION,
                actual=manifest.schema_version,
            )
        )

    if manifest.compiler_abi and manifest.compiler_abi != DEFAULT_COMPILER_ABI:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=(
                    f"compiler_abi mismatch: expected {DEFAULT_COMPILER_ABI!r}, "
                    f"got {manifest.compiler_abi!r}"
                ),
                expected=DEFAULT_COMPILER_ABI,
                actual=manifest.compiler_abi,
            )
        )

    sha_ok, sha_msg = manifest.verify_integrity(script_path=script_path)
    if not sha_ok:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=sha_msg,
            )
        )

    if isinstance(active_data, dict):
        if "active_version" in active_data and type(active_data["active_version"]) is not int:
            findings.append(
                DriftFinding(
                    skill_id=skill_id,
                    drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                    detail=(
                        "active.json active_version must be an int, "
                        f"got {type(active_data['active_version']).__name__}"
                    ),
                    expected="int",
                    actual=active_data["active_version"],
                )
            )
        elif type(active_data.get("active_version")) is int and (
            active_data["active_version"] != manifest.version
        ):
            findings.append(
                DriftFinding(
                    skill_id=skill_id,
                    drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                    detail=(
                        f"active.json active_version ({active_data['active_version']}) "
                        f"!= manifest.version ({manifest.version})"
                    ),
                    expected=active_data["active_version"],
                    actual=manifest.version,
                )
            )
        for key, actual_val in (
            ("script_sha256", manifest.script_sha256),
            ("manifest_sha256", manifest.manifest_sha256),
            ("active_sha256", manifest.manifest_sha256),
        ):
            if key not in active_data:
                continue
            expected_val = active_data[key]
            if not isinstance(expected_val, str) or not expected_val.strip():
                findings.append(
                    DriftFinding(
                        skill_id=skill_id,
                        drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                        detail=f"active.json {key} is empty or non-string",
                        expected=actual_val,
                        actual=expected_val,
                    )
                )
            elif expected_val != actual_val:
                findings.append(
                    DriftFinding(
                        skill_id=skill_id,
                        drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                        detail=f"active.json {key} mismatch",
                        expected=expected_val,
                        actual=actual_val,
                    )
                )

    # 2. Missing target symbol / module / CLI executable checks.
    for step in manifest.steps:
        sym_ok, sym_reason = _check_step_target_symbol(step, repo_root=resolved_repo)
        if not sym_ok:
            findings.append(
                DriftFinding(
                    skill_id=skill_id,
                    drift_kind=DRIFT_MISSING_TARGET_SYMBOL,
                    detail=f"step {step.step_index}: {sym_reason}",
                    step_index=step.step_index,
                )
            )

    # 3. Exit code mismatch check (opt-in or when shadow_runner provided).
    if (check_exit_code or shadow_runner is not None) and script_path is not None and script_path.is_file():
        actual_exit: int | None = None
        exit_detail = ""
        if shadow_runner is not None:
            try:
                raw_result = shadow_runner(script_path, manifest)
                actual_exit, exit_detail = _normalize_runner_result(
                    raw_result, default_expected_exit=expected_exit_code
                )
            except Exception as exc:  # noqa: BLE001
                actual_exit = -1
                exit_detail = f"shadow_runner raised: {exc}"
        else:
            try:
                proc = subprocess.run(
                    [sys.executable, str(script_path)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    cwd=str(resolved_repo) if resolved_repo is not None else None,
                    **windows_silent_subprocess_kwargs(),
                )
                actual_exit = int(proc.returncode)
                exit_detail = (proc.stderr or proc.stdout or "").strip()
            except subprocess.TimeoutExpired as exc:
                actual_exit = -1
                out_tail = _tail_text(exc.stdout)
                err_tail = _tail_text(exc.stderr)
                exit_detail = (
                    f"subprocess timed out after {timeout_s}s"
                    + (f" stderr_tail={err_tail}" if err_tail else "")
                    + (f" stdout_tail={out_tail}" if out_tail else "")
                )
            except Exception as exc:  # noqa: BLE001
                actual_exit = -1
                exit_detail = f"subprocess execution failed: {exc}"

        if actual_exit != expected_exit_code:
            findings.append(
                DriftFinding(
                    skill_id=skill_id,
                    drift_kind=DRIFT_EXIT_CODE_MISMATCH,
                    detail=(
                        f"exit code mismatch: expected {expected_exit_code}, "
                        f"got {actual_exit}"
                        + (f" ({exit_detail})" if exit_detail else "")
                    ),
                    expected=expected_exit_code,
                    actual=actual_exit,
                )
            )

    drift_kinds = sorted({f.drift_kind for f in findings})
    return PackDriftReport(
        skill_id=skill_id,
        pack_dir=str(pack_dir),
        active_version=active_version if active_version is not None else manifest.version,
        drifted=bool(findings),
        drift_kinds=drift_kinds,
        findings=findings,
        manifest_path=str(manifest_path),
        script_path=str(script_path) if script_path else None,
    )


def scan_drifted_packs(
    store_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    check_exit_code: bool = False,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    expected_exit_code: int = 0,
) -> list[PackDriftReport]:
    """Scan ``store_dir`` for drifted SmartScript v2 packs.

    Fast and zero-subprocess by default when ``check_exit_code=False`` and
    ``shadow_runner is None``.
    """
    expected_exit_code = _validate_expected_exit_code(expected_exit_code)
    root = Path(store_dir)
    if not root.is_dir():
        return []

    drifted: list[PackDriftReport] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not _has_compiled_pack_artifacts(entry):
            continue
        report = detect_pack_drift(
            entry,
            repo_root=repo_root,
            check_exit_code=check_exit_code,
            shadow_runner=shadow_runner,
            expected_exit_code=expected_exit_code,
        )
        if report.drifted:
            drifted.append(report)
    return drifted


def synthesize_candidate_pack(
    skill_dir: Path | str,
    *,
    staging_dir: Path | str | None = None,
    store_dir: Path | str | None = None,
    drift_report: PackDriftReport | None = None,
    repair_synthesizer: RepairSynthesizer | None = None,
    manifest_patch: Callable[[SmartScriptManifest], SmartScriptManifest] | None = None,
    target_version: int | None = None,
    heal_reason: str = "drift_auto_recompile",
    provenance: str = PROVENANCE_LIVE,
) -> CandidatePack:
    """Synthesize a fresh SHA-256-sealed SmartScript candidate in an isolated staging dir.

    Never mutates ``skill_dir`` in place.
    """
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )
    target_version = _validate_target_version(target_version)

    source_dir = Path(skill_dir)
    if not source_dir.is_dir():
        raise FileNotFoundError(f"SmartScript pack directory not found: {source_dir}")

    _active_data, active_version, manifest_path, _script_path, resolve_err = (
        _resolve_active_pack_paths(source_dir)
    )
    if resolve_err:
        raise ValueError(resolve_err)
    if manifest_path is None:
        raise FileNotFoundError(f"No manifest found in pack directory: {source_dir}")

    manifest_raw, read_err = _read_json_dict(manifest_path)
    if manifest_raw is None:
        raise ValueError(f"Cannot read manifest {manifest_path}: {read_err}")

    base_manifest = SmartScriptManifest.from_dict(manifest_raw)
    old_version = int(base_manifest.version)
    new_version = (
        int(target_version)
        if target_version is not None
        else max(old_version, active_version or old_version) + 1
    )

    if drift_report is not None or repair_synthesizer is not None:
        synthesis = synthesize_repair_candidate(
            drift_report,
            base_manifest,
            repair_synthesizer=repair_synthesizer,
            target_version=new_version,
            heal_reason=heal_reason,
            provenance=provenance,
        )
        if not synthesis.synthesized or synthesis.candidate_manifest is None:
            raise ValueError(synthesis.error or "repair synthesis failed")
        candidate = synthesis.candidate_manifest
    else:
        candidate = copy.deepcopy(base_manifest)
        candidate.version = new_version
        candidate.parent_version = old_version
        candidate.schema_version = DEFAULT_SCHEMA_VERSION
        candidate.manifest_schema_version = DEFAULT_SCHEMA_VERSION
        candidate.compiler_abi = DEFAULT_COMPILER_ABI
        candidate.heal_reason = heal_reason
        candidate.provenance = provenance
        candidate.compiled_at_utc = _utc_now_iso()
        candidate.degraded = False
        candidate.consecutive_failures = 0
        candidate.rollback_disabled = False
        candidate.enabled = True

    if manifest_patch is not None:
        patched = manifest_patch(candidate)
        if isinstance(patched, SmartScriptManifest):
            candidate = patched

    stage = (
        Path(staging_dir)
        if staging_dir is not None
        else Path(tempfile.mkdtemp(prefix=f"fractalpus-stage-{candidate.skill_id}-"))
    )
    stage.mkdir(parents=True, exist_ok=True)

    script_filename = f"v{candidate.version}.py"
    manifest_filename = f"v{candidate.version}.manifest.json"
    candidate.script_filename = script_filename

    source = generate_script_source(candidate, store_dir=store_dir)
    script_path = stage / script_filename
    _atomic_write_text(script_path, source)

    script_sha256 = _sha256_hex(source)
    candidate.script_sha256 = script_sha256
    manifest_sha256 = candidate.compute_sha256()
    candidate.manifest_sha256 = manifest_sha256

    manifest_out = stage / manifest_filename
    _atomic_write_text(
        manifest_out,
        json.dumps(candidate.to_dict(), indent=2, sort_keys=True) + "\n",
    )

    return CandidatePack(
        skill_id=candidate.skill_id,
        version=int(candidate.version),
        staging_dir=stage,
        manifest_path=manifest_out,
        script_path=script_path,
        manifest=candidate,
        script_sha256=script_sha256,
        manifest_sha256=manifest_sha256,
        source_dir=source_dir,
    )


def shadow_verify_candidate(
    candidate: CandidatePack,
    *,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    contract_runner: Callable[[CandidatePack], Any] | None = None,
    fixture_checks: Sequence[FixtureCheck] | None = None,
    expected_exit_code: int = 0,
    timeout_s: float = 30.0,
) -> ShadowParityResult:
    """Verify 100% SHA-256 integrity and contract parity on a staged candidate."""
    timeout_s = _validate_timeout_s(timeout_s)
    expected_exit_code = _validate_expected_exit_code(expected_exit_code)
    mismatches: list[str] = []
    sha_ok, sha_msg = candidate.manifest.verify_integrity(candidate.script_path)
    if not sha_ok:
        mismatches.append(f"sha_integrity_failed: {sha_msg}")

    if candidate.manifest.schema_version not in SUPPORTED_SMARTSCRIPT_V2_SCHEMAS:
        mismatches.append(
            f"unsupported_schema_version: {candidate.manifest.schema_version!r}"
        )

    exit_code: int | None = None
    details: dict[str, Any] = {}

    if contract_runner is not None:
        try:
            raw_contract = contract_runner(candidate)
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"contract_runner_error: {exc}")
        else:
            if isinstance(raw_contract, ShadowParityResult):
                merged_mismatches = list(mismatches) + list(raw_contract.mismatches)
                return ShadowParityResult(
                    passed=(
                        sha_ok
                        and raw_contract.passed
                        and len(merged_mismatches) == 0
                    ),
                    mismatches=merged_mismatches,
                    exit_code=raw_contract.exit_code,
                    expected_exit_code=(
                        raw_contract.expected_exit_code
                        if raw_contract.expected_exit_code is not None
                        else expected_exit_code
                    ),
                    sha256_verified=sha_ok,
                    script_sha256=candidate.script_sha256,
                    manifest_sha256=candidate.manifest_sha256,
                    details=dict(raw_contract.details),
                )
            if isinstance(raw_contract, dict):
                details.update(raw_contract)
                raw_mismatches = raw_contract.get("mismatches") or []
                if isinstance(raw_mismatches, list):
                    mismatches.extend(str(m) for m in raw_mismatches)
                if raw_contract.get("passed") is False and not raw_mismatches:
                    mismatches.append(
                        str(raw_contract.get("error") or "contract verification failed")
                    )
                if type(raw_contract.get("exit_code")) is int:
                    exit_code = raw_contract["exit_code"]
            elif raw_contract is False:
                mismatches.append("contract_runner returned False")
            elif raw_contract is True:
                exit_code = expected_exit_code
            else:
                mismatches.append(
                    f"unexpected_contract_runner_return_type: {type(raw_contract).__name__}"
                )
    elif fixture_checks:
        passed, fx_mismatches, fx_exit_code, fx_details = verify_repair_candidate(
            candidate.script_path,
            candidate.manifest,
            expected_script_sha256=candidate.script_sha256,
            expected_exit_code=expected_exit_code,
            fixture_checks=fixture_checks,
            shadow_runner=shadow_runner,
            timeout_s=timeout_s,
        )
        mismatches.extend(m for m in fx_mismatches if m not in mismatches)
        exit_code = fx_exit_code
        details.update(fx_details)
        return ShadowParityResult(
            passed=sha_ok and passed and len(mismatches) == 0,
            mismatches=mismatches,
            exit_code=exit_code,
            expected_exit_code=expected_exit_code,
            sha256_verified=sha_ok,
            script_sha256=candidate.script_sha256,
            manifest_sha256=candidate.manifest_sha256,
            details=details,
        )
    elif shadow_runner is not None:
        try:
            raw_res = shadow_runner(candidate.script_path, candidate.manifest)
            exit_code, detail = _normalize_runner_result(
                raw_res, default_expected_exit=expected_exit_code
            )
            if detail:
                details["runner_detail"] = detail
            if exit_code != expected_exit_code:
                mismatches.append(
                    f"exit_code_mismatch: expected {expected_exit_code}, got {exit_code}"
                )
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"shadow_runner_error: {exc}")
    else:
        try:
            proc = subprocess.run(
                [sys.executable, str(candidate.script_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                **windows_silent_subprocess_kwargs(),
            )
            exit_code = int(proc.returncode)
            if proc.stderr:
                details["stderr"] = proc.stderr.strip()
                details["stderr_tail"] = _tail_text(proc.stderr)
            if proc.stdout:
                details["stdout"] = proc.stdout.strip()
                details["stdout_tail"] = _tail_text(proc.stdout)
            if exit_code != expected_exit_code:
                mismatches.append(
                    f"exit_code_mismatch: expected {expected_exit_code}, got {exit_code}"
                )
        except subprocess.TimeoutExpired as exc:
            details["timed_out"] = True
            out_tail = _tail_text(exc.stdout)
            err_tail = _tail_text(exc.stderr)
            if out_tail:
                details["stdout_tail"] = out_tail
            if err_tail:
                details["stderr_tail"] = err_tail
            mismatches.append(f"subprocess_timeout: exceeded {timeout_s}s")
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"subprocess_error: {exc}")

    return ShadowParityResult(
        passed=sha_ok and len(mismatches) == 0,
        mismatches=mismatches,
        exit_code=exit_code,
        expected_exit_code=expected_exit_code,
        sha256_verified=sha_ok,
        script_sha256=candidate.script_sha256,
        manifest_sha256=candidate.manifest_sha256,
        details=details,
    )


def _restore_pack_from_backup(skill_dir: Path, backup_dir: Path) -> None:
    """Restore ``skill_dir`` to the exact contents of ``backup_dir``."""
    if not backup_dir.is_dir():
        return
    # Remove any files/dirs created in skill_dir that were not in backup_dir.
    backup_names = {p.name for p in backup_dir.iterdir()}
    for child in list(skill_dir.iterdir()):
        if child.name not in backup_names:
            if child.is_symlink():
                try:
                    child.unlink()
                except OSError:
                    pass
            elif child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    for src in backup_dir.iterdir():
        dst = skill_dir / src.name
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)


def _write_drift_recompile_receipt(
    store_dir: Path,
    outcome: RecompileOutcome,
) -> Path:
    receipt_path = store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME
    payload = {
        "schema_version": "1.0",
        "ts_utc": _utc_now_iso(),
        "skill_id": outcome.skill_id,
        "drift_kinds": list(outcome.drift_kinds),
        "candidate_sha256": outcome.candidate_sha256,
        "candidate_version": outcome.candidate_version,
        "shadow_parity": outcome.shadow_parity.to_dict(),
        "promoted": bool(outcome.promoted),
        "rolled_back": bool(outcome.rolled_back),
        "dry_run": bool(outcome.dry_run),
        "provenance": outcome.provenance,
        "error": outcome.error,
        "skipped_quarantined": bool(outcome.skipped_quarantined),
    }
    atomic_append_jsonl(receipt_path, payload)
    return receipt_path


def _promote_candidate_with_rollback(
    skill_dir: Path,
    candidate: CandidatePack,
    *,
    post_swap_hook: Callable[[Path], None] | None = None,
) -> tuple[bool, bool, str, str | None]:
    """Atomically promote ``candidate`` into ``skill_dir`` with backup + rollback.

    Returns ``(promoted, rolled_back, error, backup_dir_str)``.
    """
    backup_root = Path(tempfile.mkdtemp(prefix=f"fractalpus-backup-{candidate.skill_id}-"))
    backup_dir = backup_root / candidate.skill_id
    shutil.copytree(skill_dir, backup_dir)

    try:
        script_dst = skill_dir / candidate.script_path.name
        manifest_dst = skill_dir / candidate.manifest_path.name

        _atomic_write_text(script_dst, candidate.script_path.read_text(encoding="utf-8"))
        _atomic_write_text(
            manifest_dst, candidate.manifest_path.read_text(encoding="utf-8")
        )

        active_path = skill_dir / "active.json"
        existing_active: dict[str, Any] = {}
        if active_path.is_file():
            loaded, _ = _read_json_dict(active_path)
            if isinstance(loaded, dict):
                existing_active = loaded

        versions_set = {int(candidate.version)}
        for v in existing_active.get("versions") or []:
            if type(v) is int:
                versions_set.add(v)
        history = list(existing_active.get("history") or [])
        history.append(
            {
                "version": int(candidate.version),
                "parent_version": candidate.manifest.parent_version,
                "reason": "drift_auto_recompile",
                "timestamp_utc": _utc_now_iso(),
            }
        )
        new_active = {
            **existing_active,
            "skill_id": candidate.skill_id,
            "active_version": int(candidate.version),
            "versions": sorted(versions_set),
            "history": history,
            "script_sha256": candidate.script_sha256,
            "manifest_sha256": candidate.manifest_sha256,
            "health_state": "healthy",
            "skill_status": "active",
            "status": "active",
            "degraded": False,
        }
        _atomic_write_text(
            active_path, json.dumps(new_active, indent=2, sort_keys=True) + "\n"
        )

        if post_swap_hook is not None:
            post_swap_hook(skill_dir)

        post_check = detect_pack_drift(skill_dir, check_exit_code=False)
        if DRIFT_SCHEMA_OR_SHA_DRIFT in post_check.drift_kinds:
            raise RuntimeError(
                "post-swap schema/SHA integrity verification failed: "
                + "; ".join(
                    f.detail
                    for f in post_check.findings
                    if f.drift_kind == DRIFT_SCHEMA_OR_SHA_DRIFT
                )
            )
    except Exception as exc:  # noqa: BLE001
        _restore_pack_from_backup(skill_dir, backup_dir)
        shutil.rmtree(backup_root, ignore_errors=True)
        return False, True, str(exc), None

    shutil.rmtree(backup_root, ignore_errors=True)
    return True, False, "", None


def recompile_drifted_pack(
    store_dir: Path | str,
    skill_id: str,
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = False,
    provenance: str = PROVENANCE_LIVE,
    drift_report: PackDriftReport | None = None,
    repair_synthesizer: RepairSynthesizer | None = None,
    manifest_patch: Callable[[SmartScriptManifest], SmartScriptManifest] | None = None,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    contract_runner: Callable[[CandidatePack], Any] | None = None,
    fixture_checks: Sequence[FixtureCheck] | None = None,
    post_swap_hook: Callable[[Path], None] | None = None,
    check_exit_code: bool = False,
    expected_exit_code: int = 0,
    timeout_s: float = 30.0,
    cooldown_s: float = 300.0,
    max_cooldown_s: float = 86400.0,
    circuit_breaker_threshold: int = 1,
    now_ts: float | None = None,
) -> RecompileOutcome:
    """Recompile, shadow-verify, and atomically promote a drifted SmartScript pack."""
    timeout_s = _validate_timeout_s(timeout_s)
    expected_exit_code = _validate_expected_exit_code(expected_exit_code)
    if isinstance(cooldown_s, bool) or not isinstance(cooldown_s, (int, float)) or not math.isfinite(float(cooldown_s)) or float(cooldown_s) < 0.0:
        raise ValueError(f"cooldown_s must be a non-negative finite number, got {cooldown_s!r}")
    if isinstance(max_cooldown_s, bool) or not isinstance(max_cooldown_s, (int, float)) or not math.isfinite(float(max_cooldown_s)) or float(max_cooldown_s) < 0.0:
        raise ValueError(f"max_cooldown_s must be a non-negative finite number, got {max_cooldown_s!r}")
    if isinstance(circuit_breaker_threshold, bool) or not isinstance(circuit_breaker_threshold, int) or circuit_breaker_threshold < 1:
        raise ValueError(f"circuit_breaker_threshold must be a positive int >= 1, got {circuit_breaker_threshold!r}")
    if now_ts is not None and (isinstance(now_ts, bool) or not isinstance(now_ts, (int, float)) or not math.isfinite(float(now_ts))):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")
    cooldown = float(cooldown_s)
    max_cooldown = float(max_cooldown_s)
    now = float(time.time() if now_ts is None else now_ts)
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )

    resolved_store = Path(store_dir)
    if (
        not skill_id
        or skill_id in {".", ".."}
        or "/" in skill_id
        or "\\" in skill_id
        or Path(skill_id).is_absolute()
    ):
        raise ValueError(f"Invalid skill_id (path traversal rejected): {skill_id!r}")
    skill_dir = resolved_store / skill_id
    try:
        store_resolved = resolved_store.resolve()
        skill_resolved = skill_dir.resolve()
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to resolve skill_dir for {skill_id!r}: {exc}") from exc
    if skill_dir.is_symlink() or not skill_resolved.is_relative_to(store_resolved):
        raise ValueError(
            f"skill_id {skill_id!r} escapes store_dir or is a symlink"
        )
    # Fast-path quarantine check before invoking drift detection when caller
    # did not supply a pre-computed drift_report.
    if not dry_run and drift_report is None:
        cd_fast = _load_drift_cooldown(skill_dir)
        persisted_kinds_fast = cd_fast.get("drift_kinds")
        if bool(cd_fast.get("circuit_open")) and isinstance(persisted_kinds_fast, list):
            fast_hash = _compute_pack_content_hash(skill_dir, persisted_kinds_fast)
            if fast_hash == str(cd_fast.get("content_hash") or ""):
                attempt_count = cd_fast.get("attempt_count")
                circuit_reason = str(cd_fast.get("circuit_reason") or DRIFT_MISSING_TARGET_SYMBOL)
                last_error = _tail_text(cd_fast.get("last_error"), limit=500)
                mismatches = ["circuit_breaker_open"]
                if circuit_reason:
                    mismatches.append(circuit_reason)
                details = {
                    "circuit_open": True,
                    "skipped_quarantined": True,
                    "attempt_count": attempt_count,
                    "drift_kinds": list(persisted_kinds_fast),
                    "circuit_reason": circuit_reason,
                    "last_error": last_error,
                    "content_hash": fast_hash,
                    "stdout_tail": _tail_text(cd_fast.get("stdout_tail")),
                    "stderr_tail": _tail_text(cd_fast.get("stderr_tail")),
                }
                outcome = RecompileOutcome(
                    skill_id=skill_id,
                    drift_kinds=list(persisted_kinds_fast),
                    candidate_sha256="",
                    candidate_version=None,
                    shadow_parity=ShadowParityResult(
                        passed=False,
                        mismatches=mismatches,
                        expected_exit_code=expected_exit_code,
                        details=details,
                    ),
                    promoted=False,
                    rolled_back=False,
                    dry_run=False,
                    provenance=provenance,
                    error=(
                        f"circuit_breaker_open: skipping recompile for "
                        f"content_hash={fast_hash[:12]} after attempt_count={attempt_count} "
                        f"drift_kinds={persisted_kinds_fast} ({circuit_reason}); last_error={last_error}"
                    ),
                    skipped_quarantined=True,
                )
                receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
                return RecompileOutcome(
                    **{**outcome.__dict__, "receipt_path": str(receipt_file)}
                )

    report = drift_report or detect_pack_drift(
        skill_dir,
        repo_root=repo_root,
        check_exit_code=check_exit_code,
        shadow_runner=shadow_runner,
        expected_exit_code=expected_exit_code,
        timeout_s=timeout_s,
    )
    drift_kinds = list(report.drift_kinds)
    content_hash = _compute_pack_content_hash(skill_dir, drift_kinds)
    if not dry_run:
        cd = _load_drift_cooldown(skill_dir)
        last_hash = str(cd.get("content_hash") or "")
        if last_hash == content_hash and bool(cd.get("circuit_open")):
            attempt_count = cd.get("attempt_count")
            persisted_kinds = cd.get("drift_kinds")
            if not isinstance(persisted_kinds, list):
                persisted_kinds = list(drift_kinds)
            circuit_reason = str(cd.get("circuit_reason") or DRIFT_MISSING_TARGET_SYMBOL)
            last_error = _tail_text(cd.get("last_error"), limit=500)
            mismatches = ["circuit_breaker_open"]
            if circuit_reason:
                mismatches.append(circuit_reason)
            details = {
                "circuit_open": True,
                "skipped_quarantined": True,
                "attempt_count": attempt_count,
                "drift_kinds": persisted_kinds,
                "circuit_reason": circuit_reason,
                "last_error": last_error,
                "content_hash": content_hash,
                "stdout_tail": _tail_text(cd.get("stdout_tail")),
                "stderr_tail": _tail_text(cd.get("stderr_tail")),
            }
            outcome = RecompileOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                candidate_sha256="",
                candidate_version=None,
                shadow_parity=ShadowParityResult(
                    passed=False,
                    mismatches=mismatches,
                    expected_exit_code=expected_exit_code,
                    details=details,
                ),
                promoted=False,
                rolled_back=False,
                dry_run=False,
                provenance=provenance,
                error=(
                    f"circuit_breaker_open: skipping recompile for "
                    f"content_hash={content_hash[:12]} after attempt_count={attempt_count} "
                    f"drift_kinds={persisted_kinds} ({circuit_reason}); last_error={last_error}"
                ),
                skipped_quarantined=True,
            )
            receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
            return RecompileOutcome(
                **{**outcome.__dict__, "receipt_path": str(receipt_file)}
            )
        until_raw = cd.get("cooldown_until_ts")
        if (
            cooldown > 0.0
            and last_hash == content_hash
            and isinstance(until_raw, (int, float))
            and not isinstance(until_raw, bool)
            and now < float(until_raw)
        ):
            cooldown_details: dict[str, Any] = {
                "cooldown_active": True,
                "content_hash": content_hash,
                "cooldown_until_ts": float(until_raw),
                "stdout_tail": _tail_text(cd.get("stdout_tail")),
                "stderr_tail": _tail_text(cd.get("stderr_tail")),
            }
            if "attempt_count" in cd:
                cooldown_details["attempt_count"] = cd.get("attempt_count")
            if "effective_cooldown_s" in cd:
                cooldown_details["effective_cooldown_s"] = cd.get("effective_cooldown_s")
            outcome = RecompileOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                candidate_sha256="",
                candidate_version=None,
                shadow_parity=ShadowParityResult(
                    passed=False,
                    mismatches=["cooldown_active"],
                    expected_exit_code=expected_exit_code,
                    details=cooldown_details,
                ),
                promoted=False,
                rolled_back=False,
                dry_run=False,
                provenance=provenance,
                error=(
                    f"cooldown_active: skipping recompile retry for "
                    f"content_hash={content_hash[:12]} until {float(until_raw):.1f}"
                ),
            )
            receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
            return RecompileOutcome(
                **{**outcome.__dict__, "receipt_path": str(receipt_file)}
            )

    with tempfile.TemporaryDirectory(prefix=f"fractalpus-drift-{skill_id}-") as tmp_dir:
        try:
            candidate = synthesize_candidate_pack(
                skill_dir,
                staging_dir=Path(tmp_dir),
                store_dir=resolved_store,
                drift_report=report,
                repair_synthesizer=repair_synthesizer,
                manifest_patch=manifest_patch,
                provenance=provenance,
            )
        except Exception as exc:  # noqa: BLE001
            if not dry_run:
                _save_drift_cooldown(
                    skill_dir,
                    content_hash=content_hash,
                    error=str(exc),
                    cooldown_s=cooldown,
                    now_ts=now,
                    stderr_tail=_tail_text(exc),
                    drift_kinds=drift_kinds,
                    max_cooldown_s=max_cooldown,
                    circuit_breaker_threshold=circuit_breaker_threshold,
                )
            outcome = RecompileOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                candidate_sha256="",
                candidate_version=None,
                shadow_parity=ShadowParityResult(
                    passed=False,
                    mismatches=[f"synthesis_failed: {exc}"],
                    expected_exit_code=expected_exit_code,
                ),
                promoted=False,
                rolled_back=False,
                dry_run=dry_run,
                provenance=provenance,
                error=str(exc),
            )
            receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
            return RecompileOutcome(
                **{**outcome.__dict__, "receipt_path": str(receipt_file)}
            )

        parity = shadow_verify_candidate(
            candidate,
            shadow_runner=shadow_runner,
            contract_runner=contract_runner,
            fixture_checks=fixture_checks,
            expected_exit_code=expected_exit_code,
            timeout_s=timeout_s,
        )

        baseline_receipt = {
            "exit_code": expected_exit_code,
            "schema_version": DEFAULT_SCHEMA_VERSION,
            "output_keys": list(parity.details.get("baseline_output_keys") or ()),
        }
        candidate_exit_code = (
            parity.exit_code
            if parity.exit_code is not None
            else (expected_exit_code if parity.passed else 1)
        )
        candidate_receipt = {
            "exit_code": candidate_exit_code,
            "passed": bool(parity.passed),
            "schema_version": candidate.manifest.schema_version,
            "output_keys": list(parity.details.get("output_keys") or ()),
        }
        canary_decision = evaluate_drift_canary_promotion(
            baseline_receipt,
            candidate_receipt,
            candidate.manifest_path,
            skill_id=skill_id,
            receipt_dir=None if dry_run else resolved_store / ".canary_receipts",
        )

        if not parity.passed or not canary_decision.promoted:
            combined_reasons = list(parity.mismatches)
            for reason in canary_decision.divergence_reasons:
                if reason not in combined_reasons:
                    combined_reasons.append(reason)
            err_msg = "; ".join(combined_reasons) or "shadow parity verification failed"
            if not dry_run:
                _save_drift_cooldown(
                    skill_dir,
                    content_hash=content_hash,
                    error=err_msg,
                    cooldown_s=cooldown,
                    now_ts=now,
                    stdout_tail=_tail_text(parity.details.get("stdout_tail") or parity.details.get("stdout")),
                    stderr_tail=_tail_text(parity.details.get("stderr_tail") or parity.details.get("stderr")),
                    drift_kinds=drift_kinds,
                    max_cooldown_s=max_cooldown,
                    circuit_breaker_threshold=circuit_breaker_threshold,
                )
            outcome = RecompileOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                candidate_sha256=candidate.manifest_sha256,
                candidate_version=candidate.version,
                shadow_parity=parity,
                promoted=False,
                rolled_back=False,
                dry_run=dry_run,
                provenance=provenance,
                error=err_msg,
            )
            receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
            return RecompileOutcome(
                **{**outcome.__dict__, "receipt_path": str(receipt_file)}
            )

        if dry_run:
            outcome = RecompileOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                candidate_sha256=candidate.manifest_sha256,
                candidate_version=candidate.version,
                shadow_parity=parity,
                promoted=False,
                rolled_back=False,
                dry_run=True,
                provenance=provenance,
            )
            receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
            return RecompileOutcome(
                **{**outcome.__dict__, "receipt_path": str(receipt_file)}
            )

        promoted, rolled_back, swap_err, backup_dir = _promote_candidate_with_rollback(
            skill_dir,
            candidate,
            post_swap_hook=post_swap_hook,
        )
        skipped_quarantined = False
        if promoted:
            post_check = detect_pack_drift(
                skill_dir,
                repo_root=repo_root,
                check_exit_code=False,
            )
            persistent_kinds = sorted(set(post_check.drift_kinds) & set(drift_kinds))
            if persistent_kinds:
                non_conv_err = (
                    f"post_recompile_non_converging: drift persisted after promotion "
                    f"({', '.join(persistent_kinds)})"
                )
                cd_state = _save_drift_cooldown(
                    skill_dir,
                    content_hash=_compute_pack_content_hash(skill_dir, persistent_kinds),
                    error=non_conv_err,
                    cooldown_s=cooldown,
                    now_ts=now,
                    stderr_tail=_tail_text(non_conv_err),
                    drift_kinds=persistent_kinds,
                    max_cooldown_s=max_cooldown,
                    circuit_breaker_threshold=circuit_breaker_threshold,
                    non_converging=True,
                )
                if bool(cd_state.get("circuit_open")):
                    skipped_quarantined = True
                    swap_err = (
                        f"circuit_breaker_open: {cd_state.get('circuit_reason') or non_conv_err}"
                    )
                    promoted = False
                else:
                    swap_err = non_conv_err
            else:
                _clear_drift_cooldown(skill_dir)
        else:
            _save_drift_cooldown(
                skill_dir,
                content_hash=content_hash,
                error=swap_err or "promotion rolled back",
                cooldown_s=cooldown,
                now_ts=now,
                stderr_tail=_tail_text(swap_err),
                drift_kinds=drift_kinds,
                max_cooldown_s=max_cooldown,
                circuit_breaker_threshold=circuit_breaker_threshold,
            )
        outcome = RecompileOutcome(
            skill_id=skill_id,
            drift_kinds=drift_kinds,
            candidate_sha256=candidate.manifest_sha256,
            candidate_version=candidate.version,
            shadow_parity=parity,
            promoted=promoted,
            rolled_back=rolled_back,
            dry_run=False,
            provenance=provenance,
            error=swap_err,
            backup_dir=backup_dir,
            skipped_quarantined=skipped_quarantined,
        )
        receipt_file = _write_drift_recompile_receipt(resolved_store, outcome)
        return RecompileOutcome(
            **{**outcome.__dict__, "receipt_path": str(receipt_file)}
        )


def auto_recompile_drifted_packs(
    store_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = False,
    provenance: str = PROVENANCE_LIVE,
    repair_synthesizer: RepairSynthesizer | None = None,
    manifest_patch: Callable[[SmartScriptManifest], SmartScriptManifest] | None = None,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    contract_runner: Callable[[CandidatePack], Any] | None = None,
    fixture_checks: Sequence[FixtureCheck] | None = None,
    post_swap_hook: Callable[[Path], None] | None = None,
    check_exit_code: bool = False,
    expected_exit_code: int = 0,
    drifted_reports: Sequence[PackDriftReport] | None = None,
) -> list[RecompileOutcome]:
    """Scan (or consume pre-scanned) drifted packs and attempt closed-loop recompilation."""
    expected_exit_code = _validate_expected_exit_code(expected_exit_code)
    resolved_store = Path(store_dir)
    reports = (
        list(drifted_reports)
        if drifted_reports is not None
        else scan_drifted_packs(
            resolved_store,
            repo_root=repo_root,
            check_exit_code=check_exit_code,
            shadow_runner=shadow_runner,
            expected_exit_code=expected_exit_code,
        )
    )
    outcomes: list[RecompileOutcome] = []
    for report in reports:
        if not report.drifted:
            continue
        outcome = recompile_drifted_pack(
            resolved_store,
            report.skill_id,
            repo_root=repo_root,
            dry_run=dry_run,
            provenance=provenance,
            drift_report=report,
            repair_synthesizer=repair_synthesizer,
            manifest_patch=manifest_patch,
            shadow_runner=shadow_runner,
            contract_runner=contract_runner,
            fixture_checks=fixture_checks,
            post_swap_hook=post_swap_hook,
            check_exit_code=check_exit_code,
            expected_exit_code=expected_exit_code,
        )
        outcomes.append(outcome)
    return outcomes


def check_three_gear_integrity(manifest_data: dict[str, Any]) -> list[DriftFinding]:
    """Verify a SmartScript manifest preserves its 3-Gear (S0+S1+S2) structure.

    Detects S0-only flattening drift as ``DRIFT_SCHEMA_OR_SHA_DRIFT`` findings
    so drifted packs can be flagged for 3-Gear recompilation.
    """
    skill_id = str(manifest_data.get("skill_id") or manifest_data.get("id") or "unknown")
    findings: list[DriftFinding] = []
    gears = manifest_data.get("gears")
    if not isinstance(gears, dict):
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail="3-gear anti-flattening drift: manifest missing 'gears' mapping (S0+S1+S2 required)",
                expected=("s0", "s1", "s2"),
                actual=None,
            )
        )
        return findings

    missing = [g for g in ("s0", "s1", "s2") if not isinstance(gears.get(g), dict)]
    if missing:
        findings.append(
            DriftFinding(
                skill_id=skill_id,
                drift_kind=DRIFT_SCHEMA_OR_SHA_DRIFT,
                detail=f"3-gear anti-flattening drift: manifest missing gear(s) {missing}",
                expected=("s0", "s1", "s2"),
                actual=sorted(gears.keys()),
            )
        )
    return findings

