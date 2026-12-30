"""Fail-closed SmartScript selector migration engine and drift recovery runner."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.selector_migration.registry import (
    DEFAULT_STORE_DIR,
    MigrationStateError,
    SelectorMigrationError,
    SelectorMigrationRecord,
    atomic_write_bytes,
    atomic_write_json,
    get_migration,
    lookup_migration,
    record_migration,
    sha256_bytes,
    update_migration,
    utc_now_iso,
)

SELECTOR_KEYS: tuple[str, ...] = ("selector", "css_selector", "data_testid")
NESTED_STEP_KEYS: tuple[str, ...] = ("args", "params", "target")


class SelectorDriftError(SelectorMigrationError):
    """Raised by a step executor when a SmartScript selector fails due to UI drift."""


@dataclass
class RecoveryProposal:
    """Proposed selector replacement returned by a recovery function (e.g. Jev Vision)."""

    new_selector: str
    confidence: float
    verified_jev_receipt_id: str
    cost_usd: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ShadowReplayResult:
    """Outcome of shadow-replaying a candidate selector replacement."""

    passed: bool
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MigrationApplyResult:
    """Outcome of applying (or refusing to apply) a selector migration."""

    applied: bool
    migration_id: str
    status: str
    affected_files: list[str] = field(default_factory=list)
    backup_dir: str | None = None
    replaced_count: int = 0
    reason: str = ""
    record: SelectorMigrationRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.record is not None:
            data["record"] = self.record.to_dict()
        return data


@dataclass
class SmartScriptRunResult:
    """Outcome of executing a SmartScript with automatic migration lookup/recovery."""

    ok: bool
    script_path: str
    steps_executed: int
    jev_invoked: bool = False
    jev_calls: int = 0
    cost_usd: float = 0.0
    migration_id: str | None = None
    applied_selector_upgrades: list[str] = field(default_factory=list)
    step_results: list[Any] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _replace_selectors_in_mapping(
    mapping: dict[str, Any],
    old_selector: str,
    new_selector: str,
) -> int:
    """Replace exact-matching selector fields in a single mapping, returning count."""
    replaced = 0
    for key in SELECTOR_KEYS:
        value = mapping.get(key)
        if isinstance(value, str) and value == old_selector:
            mapping[key] = new_selector
            replaced += 1
    return replaced


def _replace_selectors_in_script_data(
    data: Any,
    old_selector: str,
    new_selector: str,
) -> int:
    """Replace exact-matching selector fields inside a SmartScript JSON structure."""
    if not isinstance(data, dict):
        return 0
    steps = data.get("steps")
    if not isinstance(steps, list):
        return 0

    replaced = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        replaced += _replace_selectors_in_mapping(step, old_selector, new_selector)
        for nested_key in NESTED_STEP_KEYS:
            nested = step.get(nested_key)
            if isinstance(nested, dict):
                replaced += _replace_selectors_in_mapping(
                    nested, old_selector, new_selector
                )
    return replaced


def _get_step_selector(step: dict[str, Any]) -> str | None:
    """Extract the primary selector string from a SmartScript step, if present."""
    for key in SELECTOR_KEYS:
        value = step.get(key)
        if isinstance(value, str) and value:
            return value
    for nested_key in NESTED_STEP_KEYS:
        nested = step.get(nested_key)
        if isinstance(nested, dict):
            for key in SELECTOR_KEYS:
                value = nested.get(key)
                if isinstance(value, str) and value:
                    return value
    return None


def _normalize_proposal(raw: Any) -> RecoveryProposal:
    """Normalize recovery_fn output (RecoveryProposal, dict, or 3-tuple)."""
    if isinstance(raw, RecoveryProposal):
        return raw
    if isinstance(raw, dict):
        return RecoveryProposal(
            new_selector=str(raw["new_selector"]),
            confidence=float(raw["confidence"]),
            verified_jev_receipt_id=str(raw["verified_jev_receipt_id"]),
            cost_usd=float(raw.get("cost_usd", 0.0)),
            metadata=dict(raw.get("metadata", {})),
        )
    if isinstance(raw, tuple) and len(raw) == 3:
        new_selector, confidence, receipt_id = raw
        return RecoveryProposal(
            new_selector=str(new_selector),
            confidence=float(confidence),
            verified_jev_receipt_id=str(receipt_id),
        )
    raise TypeError(
        "recovery_fn must return RecoveryProposal, dict, or "
        "(new_selector, confidence, verified_jev_receipt_id) 3-tuple"
    )


def _normalize_shadow_replay(raw: Any) -> ShadowReplayResult:
    """Normalize shadow_replay_fn output (ShadowReplayResult, dict, or bool)."""
    if isinstance(raw, ShadowReplayResult):
        return raw
    if isinstance(raw, bool):
        return ShadowReplayResult(passed=raw)
    if isinstance(raw, dict):
        return ShadowReplayResult(
            passed=bool(raw.get("passed", False)),
            reason=str(raw.get("reason", "")),
            details=dict(raw.get("details", {})),
        )
    raise TypeError(
        "shadow_replay_fn must return bool, ShadowReplayResult, or dict with 'passed'"
    )


def _format_json_bytes(data: Any) -> bytes:
    """Serialize JSON deterministically as UTF-8 bytes."""
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def upgrade_smartscripts(
    migration_id: str,
    scripts_dir: Path | str,
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> MigrationApplyResult:
    """Apply a verified selector migration to all matching SmartScript JSON files.

    Fail-closed: refuses to mutate any file unless ``shadow_replay_passed`` is True
    or ``status == "verified"``. Raises ``MigrationStateError`` if already applied.
    """
    store_path = Path(store_dir)
    scripts_path = Path(scripts_dir)
    record = get_migration(migration_id, store_dir=store_path)

    if record.status == "applied":
        raise MigrationStateError(
            f"Migration {migration_id} is already applied"
        )
    if not (record.shadow_replay_passed is True or record.status == "verified"):
        return MigrationApplyResult(
            applied=False,
            migration_id=migration_id,
            status=record.status,
            reason=(
                "Refusing to apply migration without shadow replay verification "
                f"(status={record.status}, shadow_replay_passed={record.shadow_replay_passed})"
            ),
            record=record,
        )

    pending_updates: list[tuple[Path, str, bytes, bytes, int]] = []
    if scripts_path.exists():
        for json_file in sorted(scripts_path.rglob("*.json")):
            if not json_file.is_file():
                continue
            raw_bytes = json_file.read_bytes()
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            replaced_count = _replace_selectors_in_script_data(
                parsed, record.old_selector, record.new_selector
            )
            if replaced_count > 0:
                rel_path = json_file.relative_to(scripts_path).as_posix()
                post_bytes = _format_json_bytes(parsed)
                pending_updates.append(
                    (json_file, rel_path, raw_bytes, post_bytes, replaced_count)
                )

    backup_dir = store_path / "backups" / migration_id
    backup_dir.mkdir(parents=True, exist_ok=True)

    manifest_files: list[dict[str, Any]] = []
    affected_files: list[str] = []
    total_replaced = 0

    # Phase 1: Write immutable raw-byte backups before mutating any target file.
    for json_file, rel_path, raw_bytes, post_bytes, replaced_count in pending_updates:
        backup_rel = f"files/{rel_path}"
        backup_file = backup_dir / backup_rel
        atomic_write_bytes(backup_file, raw_bytes)
        manifest_files.append(
            {
                "path": str(json_file),
                "rel_path": rel_path,
                "backup_file": backup_rel,
                "pre_sha256": sha256_bytes(raw_bytes),
                "post_sha256": sha256_bytes(post_bytes),
                "pre_size": len(raw_bytes),
                "replaced_count": replaced_count,
            }
        )
        affected_files.append(str(json_file))
        total_replaced += replaced_count

    manifest = {
        "migration_id": migration_id,
        "created_utc": utc_now_iso(),
        "scripts_dir": str(scripts_path),
        "files": manifest_files,
    }
    atomic_write_json(backup_dir / "manifest.json", manifest)

    # Phase 2: Atomically replace every affected target SmartScript file.
    for json_file, _rel_path, _raw_bytes, post_bytes, _replaced_count in pending_updates:
        atomic_write_bytes(json_file, post_bytes)

    updated = update_migration(
        migration_id,
        store_dir=store_path,
        status="applied",
        applied_utc=utc_now_iso(),
        affected_files=affected_files,
        backup_dir=str(backup_dir),
        shadow_replay_passed=True,
    )
    return MigrationApplyResult(
        applied=True,
        migration_id=migration_id,
        status=updated.status,
        affected_files=affected_files,
        backup_dir=str(backup_dir),
        replaced_count=total_replaced,
        record=updated,
    )


def apply_migration(
    migration_id: str | None = None,
    *,
    scripts_dir: Path | str,
    store_dir: Path | str = DEFAULT_STORE_DIR,
    app_id: str | None = None,
    app_version_or_hash: str | None = None,
    old_selector: str | None = None,
    new_selector: str | None = None,
    confidence: float | None = None,
    verified_jev_receipt_id: str | None = None,
    shadow_replay_passed: bool = False,
) -> MigrationApplyResult:
    """Apply an existing migration by id, or record and conditionally apply a new one."""
    if migration_id is not None:
        return upgrade_smartscripts(
            migration_id,
            scripts_dir=scripts_dir,
            store_dir=store_dir,
        )

    missing = [
        name
        for name, val in (
            ("app_id", app_id),
            ("app_version_or_hash", app_version_or_hash),
            ("old_selector", old_selector),
            ("new_selector", new_selector),
            ("confidence", confidence),
            ("verified_jev_receipt_id", verified_jev_receipt_id),
        )
        if val is None
    ]
    if missing:
        raise ValueError(
            f"Missing required arguments to record migration: {', '.join(missing)}"
        )

    record = record_migration(
        app_id=str(app_id),
        app_version_or_hash=str(app_version_or_hash),
        old_selector=str(old_selector),
        new_selector=str(new_selector),
        confidence=float(confidence),  # type: ignore[arg-type]
        verified_jev_receipt_id=str(verified_jev_receipt_id),
        shadow_replay_passed=shadow_replay_passed,
        store_dir=store_dir,
    )

    if not shadow_replay_passed:
        return MigrationApplyResult(
            applied=False,
            migration_id=record.migration_id,
            status=record.status,
            reason="Shadow replay has not passed; SmartScripts were not mutated.",
            record=record,
        )

    update_migration(
        record.migration_id,
        store_dir=store_dir,
        status="verified",
        shadow_replay_passed=True,
    )
    return upgrade_smartscripts(
        record.migration_id,
        scripts_dir=scripts_dir,
        store_dir=store_dir,
    )


def heal_and_migrate_selector(
    app_id: str,
    app_version_or_hash: str,
    old_selector: str,
    *,
    scripts_dir: Path | str,
    recovery_fn: Callable[[str, str, str], Any],
    shadow_replay_fn: Callable[[str, str, SelectorMigrationRecord], Any],
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> MigrationApplyResult:
    """Recover a drifted selector, verify via shadow replay, and migrate SmartScripts."""
    proposal = _normalize_proposal(
        recovery_fn(app_id, app_version_or_hash, old_selector)
    )
    record = record_migration(
        app_id=app_id,
        app_version_or_hash=app_version_or_hash,
        old_selector=old_selector,
        new_selector=proposal.new_selector,
        confidence=proposal.confidence,
        verified_jev_receipt_id=proposal.verified_jev_receipt_id,
        shadow_replay_passed=False,
        store_dir=store_dir,
    )

    replay_result = _normalize_shadow_replay(
        shadow_replay_fn(old_selector, proposal.new_selector, record)
    )
    if not replay_result.passed:
        reason = replay_result.reason or "Shadow replay failed"
        failed_record = update_migration(
            record.migration_id,
            store_dir=store_dir,
            status="failed",
            shadow_replay_passed=False,
            error=reason,
        )
        return MigrationApplyResult(
            applied=False,
            migration_id=record.migration_id,
            status=failed_record.status,
            reason=reason,
            record=failed_record,
        )

    update_migration(
        record.migration_id,
        store_dir=store_dir,
        status="verified",
        shadow_replay_passed=True,
    )
    return upgrade_smartscripts(
        record.migration_id,
        scripts_dir=scripts_dir,
        store_dir=store_dir,
    )


def _is_drift_result(result: Any) -> bool:
    """Return True if a step_executor result dict signals selector drift."""
    return (
        isinstance(result, dict)
        and result.get("ok") is False
        and result.get("drift") is True
    )


def run_smartscript_with_migrations(
    script_path: Path | str,
    *,
    app_id: str,
    app_version_or_hash: str,
    step_executor: Callable[[dict[str, Any], str | None], Any],
    scripts_dir: Path | str | None = None,
    store_dir: Path | str = DEFAULT_STORE_DIR,
    recovery_fn: Callable[[str, str, str], Any] | None = None,
    shadow_replay_fn: Callable[[str, str, SelectorMigrationRecord], Any] | None = None,
) -> SmartScriptRunResult:
    """Execute a SmartScript JSON file with registry lookup and optional drift healing."""
    script_file = Path(script_path)
    target_scripts_dir = Path(scripts_dir) if scripts_dir is not None else script_file.parent
    data = json.loads(script_file.read_text(encoding="utf-8"))
    steps = data.get("steps", []) if isinstance(data, dict) else []

    steps_executed = 0
    jev_invoked = False
    jev_calls = 0
    cost_usd = 0.0
    last_migration_id: str | None = None
    applied_upgrades: list[str] = []
    step_results: list[Any] = []

    for step in steps:
        selector = _get_step_selector(step) if isinstance(step, dict) else None
        drift_error: str | None = None
        result: Any = None

        try:
            result = step_executor(step, selector)
            if _is_drift_result(result):
                drift_error = str(result.get("error", "Selector drift detected"))
        except SelectorDriftError as exc:
            drift_error = str(exc)

        if drift_error is None:
            steps_executed += 1
            step_results.append(result)
            continue

        if not selector:
            return SmartScriptRunResult(
                ok=False,
                script_path=str(script_file),
                steps_executed=steps_executed,
                jev_invoked=jev_invoked,
                jev_calls=jev_calls,
                cost_usd=cost_usd,
                migration_id=last_migration_id,
                applied_selector_upgrades=applied_upgrades,
                step_results=step_results,
                error=drift_error,
            )

        existing = lookup_migration(
            app_id,
            app_version_or_hash,
            selector,
            store_dir=store_dir,
        )
        if existing is not None and existing.status == "applied":
            new_selector = existing.new_selector
            last_migration_id = existing.migration_id
            applied_upgrades.append(f"{selector} -> {new_selector}")
            retry_result = step_executor(step, new_selector)
            if _is_drift_result(retry_result):
                return SmartScriptRunResult(
                    ok=False,
                    script_path=str(script_file),
                    steps_executed=steps_executed,
                    jev_invoked=jev_invoked,
                    jev_calls=jev_calls,
                    cost_usd=cost_usd,
                    migration_id=last_migration_id,
                    applied_selector_upgrades=applied_upgrades,
                    step_results=step_results,
                    error=str(retry_result.get("error", "Retry failed after migration")),
                )
            steps_executed += 1
            step_results.append(retry_result)
            continue

        if recovery_fn is None or shadow_replay_fn is None:
            return SmartScriptRunResult(
                ok=False,
                script_path=str(script_file),
                steps_executed=steps_executed,
                jev_invoked=jev_invoked,
                jev_calls=jev_calls,
                cost_usd=cost_usd,
                migration_id=last_migration_id,
                applied_selector_upgrades=applied_upgrades,
                step_results=step_results,
                error=drift_error,
            )

        captured_cost = 0.0

        def _wrapped_recovery(
            r_app_id: str,
            r_app_version: str,
            r_old_selector: str,
        ) -> RecoveryProposal:
            nonlocal captured_cost
            proposal = _normalize_proposal(
                recovery_fn(r_app_id, r_app_version, r_old_selector)
            )
            captured_cost = proposal.cost_usd
            return proposal

        apply_result = heal_and_migrate_selector(
            app_id,
            app_version_or_hash,
            selector,
            scripts_dir=target_scripts_dir,
            recovery_fn=_wrapped_recovery,
            shadow_replay_fn=shadow_replay_fn,
            store_dir=store_dir,
        )
        jev_invoked = True
        jev_calls += 1
        cost_usd += captured_cost
        last_migration_id = apply_result.migration_id

        if not apply_result.applied or apply_result.record is None:
            return SmartScriptRunResult(
                ok=False,
                script_path=str(script_file),
                steps_executed=steps_executed,
                jev_invoked=jev_invoked,
                jev_calls=jev_calls,
                cost_usd=cost_usd,
                migration_id=last_migration_id,
                applied_selector_upgrades=applied_upgrades,
                step_results=step_results,
                error=apply_result.reason or drift_error,
            )

        new_selector = apply_result.record.new_selector
        applied_upgrades.append(f"{selector} -> {new_selector}")
        retry_result = step_executor(step, new_selector)
        if _is_drift_result(retry_result):
            return SmartScriptRunResult(
                ok=False,
                script_path=str(script_file),
                steps_executed=steps_executed,
                jev_invoked=jev_invoked,
                jev_calls=jev_calls,
                cost_usd=cost_usd,
                migration_id=last_migration_id,
                applied_selector_upgrades=applied_upgrades,
                step_results=step_results,
                error=str(retry_result.get("error", "Retry failed after healing")),
            )
        steps_executed += 1
        step_results.append(retry_result)

    return SmartScriptRunResult(
        ok=True,
        script_path=str(script_file),
        steps_executed=steps_executed,
        jev_invoked=jev_invoked,
        jev_calls=jev_calls,
        cost_usd=cost_usd,
        migration_id=last_migration_id,
        applied_selector_upgrades=applied_upgrades,
        step_results=step_results,
    )
