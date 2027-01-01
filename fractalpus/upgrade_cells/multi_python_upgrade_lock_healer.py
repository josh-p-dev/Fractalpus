"""Multi-Python upgrade sentinel lock retention and transient degraded-organ healer.

Pure Python 3.10+ stdlib (zero third-party runtime dependencies).
Holds ``<ops_dir>/.upgrade_in_progress.lock`` atomically across the entire
multi-Python interpreter upgrade loop, refreshes the lock TTL before each
interpreter step, guarantees cleanup in ``finally``, and auto-resolves
transient ``ModuleNotFoundError`` entries for known upgrade-window organs ONLY
after live cross-interpreter import parity passes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.mid_upgrade_degraded_heal_verifier import (
    DEGRADED_ORGANS_FILENAME,
    HEALED_ORGANS_FILENAME,
    _atomic_append_jsonl,
    _atomic_write_lines,
    extract_missing_module,
)
from fractalpus.upgrade_cells.multi_python_parity_verifier import (
    verify_multi_python_parity,
)
from fractalpus.upgrade_cells.upgrade_sentinel_lock import (
    DEFAULT_TTL_SECONDS,
    is_upgrade_in_progress,
    refresh_upgrade_lock,
    upgrade_in_progress_lock,
)

SCHEMA_VERSION = "fractalpus.multi_python_upgrade_lock_healer.v1"

TARGET_TRANSIENT_ORGANS: dict[str, tuple[str, ...]] = {
    "routing_economy": ("fractalpus.routing_economy",),
    "gh_issue_living_spec_fetch": ("fractalpus.bus_cells.budget_circuit_cell",),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_sha384(payload: Mapping[str, Any]) -> str:
    """Return a deterministic lowercase hex SHA-384 digest over canonical JSON."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha384(raw.encode("utf-8")).hexdigest()


def _parity_report_ok(report: Any) -> bool:
    if isinstance(report, bool):
        return report
    for attr in ("ok", "parity_ok"):
        val = getattr(report, attr, None)
        if isinstance(val, bool):
            return val
    if isinstance(report, Mapping):
        for key in ("ok", "parity_ok"):
            val = report.get(key)
            if isinstance(val, bool):
                return val
    return False


@dataclass
class InterpreterUpgradeStepResult:
    """Outcome of a single interpreter step inside a locked multi-Python upgrade."""

    executable: str
    succeeded: bool
    lock_held: bool
    lock_refreshed: bool
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "succeeded": self.succeeded,
            "lock_held": self.lock_held,
            "lock_refreshed": self.lock_refreshed,
            "error": self.error,
        }


@dataclass
class DegradedOrganHealReceipt:
    """Audit receipt for auto-resolved transient ``degraded_organs.jsonl`` rows."""

    schema: str = SCHEMA_VERSION
    healed_utc: str = ""
    healed_count: int = 0
    remaining_count: int = 0
    verified_modules: list[str] = field(default_factory=list)
    parity_ok: bool = True
    healed_rows: list[dict[str, Any]] = field(default_factory=list)
    sha384_digest: str = ""

    def __post_init__(self) -> None:
        if not self.sha384_digest:
            self.sha384_digest = _canonical_sha384(self._digest_payload())

    def _digest_payload(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "healed_utc": self.healed_utc,
            "healed_count": self.healed_count,
            "remaining_count": self.remaining_count,
            "verified_modules": list(self.verified_modules),
            "parity_ok": self.parity_ok,
            "healed_rows": list(self.healed_rows),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self._digest_payload()
        data["sha384_digest"] = self.sha384_digest
        return data


@dataclass
class MultiPythonUpgradeLockReport:
    """Aggregate report for a locked multi-Python upgrade and optional heal pass."""

    schema: str = SCHEMA_VERSION
    interpreters_attempted: int = 0
    interpreters_succeeded: int = 0
    lock_held_during_all_steps: bool = True
    lock_refreshes: int = 0
    lock_released_on_exit: bool = False
    steps: list[InterpreterUpgradeStepResult] = field(default_factory=list)
    heal_receipt: DegradedOrganHealReceipt | None = None
    sha384_digest: str = ""

    def __post_init__(self) -> None:
        if not self.sha384_digest:
            self.sha384_digest = _canonical_sha384(self._digest_payload())

    def _digest_payload(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "interpreters_attempted": self.interpreters_attempted,
            "interpreters_succeeded": self.interpreters_succeeded,
            "lock_held_during_all_steps": self.lock_held_during_all_steps,
            "lock_refreshes": self.lock_refreshes,
            "lock_released_on_exit": self.lock_released_on_exit,
            "steps": [step.to_dict() for step in self.steps],
            "heal_receipt": (
                self.heal_receipt.to_dict() if self.heal_receipt is not None else None
            ),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self._digest_payload()
        data["sha384_digest"] = self.sha384_digest
        return data


def _resolve_organ_modules(
    row: Mapping[str, Any],
    organs_map: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return deduplicated required module names for a candidate transient row."""
    organ = str(row.get("organ") or "").strip()
    modules: list[str] = []
    seen: set[str] = set()

    extracted = extract_missing_module(dict(row))
    if extracted and extracted != organ and extracted not in seen:
        seen.add(extracted)
        modules.append(extracted)

    for backing in organs_map.get(organ, ()):
        if backing and backing not in seen:
            seen.add(backing)
            modules.append(backing)

    if not modules and extracted:
        modules.append(extracted)

    return tuple(modules)


def auto_resolve_degraded_organs(
    *,
    ops_dir: Path | str | None = None,
    degraded_path: Path | str | None = None,
    healed_path: Path | str | None = None,
    python_executables: Sequence[str | Path] | None = None,
    target_organs: Mapping[str, Sequence[str]] | None = None,
    parity_verifier: Callable[..., Any] | None = None,
    timeout: float = 30.0,
) -> DegradedOrganHealReceipt:
    """Resolve transient ``ModuleNotFoundError`` rows ONLY after parity passes.

    Unparseable lines, non-dict JSON, unrelated organs, and non-
    ``ModuleNotFoundError`` rows are always preserved untouched. Healed rows
    are atomically appended to ``degraded_organs.healed.jsonl`` BEFORE
    ``degraded_organs.jsonl`` is atomically rewritten.
    """
    ops_path = Path(ops_dir) if ops_dir is not None else None
    resolved_degraded = (
        Path(degraded_path)
        if degraded_path is not None
        else (ops_path / DEGRADED_ORGANS_FILENAME if ops_path is not None else None)
    )
    resolved_healed = (
        Path(healed_path)
        if healed_path is not None
        else (ops_path / HEALED_ORGANS_FILENAME if ops_path is not None else None)
    )
    if resolved_degraded is None or resolved_healed is None:
        raise ValueError("Provide ops_dir or both degraded_path and healed_path")

    organs_map: dict[str, tuple[str, ...]] = (
        {str(k): tuple(str(m) for m in v) for k, v in target_organs.items()}
        if target_organs is not None
        else dict(TARGET_TRANSIENT_ORGANS)
    )
    healed_utc = _utc_now_iso()

    if not resolved_degraded.is_file():
        return DegradedOrganHealReceipt(
            healed_utc=healed_utc,
            healed_count=0,
            remaining_count=0,
            verified_modules=[],
            parity_ok=True,
            healed_rows=[],
        )

    verifier = (
        parity_verifier if parity_verifier is not None else verify_multi_python_parity
    )
    parity_cache: dict[tuple[str, ...], bool] = {}

    def _check_parity(mods: tuple[str, ...]) -> bool:
        if mods in parity_cache:
            return parity_cache[mods]
        if not mods:
            parity_cache[mods] = False
            return False
        report = verifier(
            required_modules=list(mods),
            python_executables=(
                [str(p) for p in python_executables]
                if python_executables is not None
                else None
            ),
            timeout=timeout,
        )
        ok = _parity_report_ok(report)
        parity_cache[mods] = ok
        return ok

    raw_text = resolved_degraded.read_text(encoding="utf-8", errors="replace")
    healed_rows: list[dict[str, Any]] = []
    remaining_lines: list[str] = []
    verified_modules: list[str] = []
    seen_verified: set[str] = set()
    all_checked_ok = True

    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            remaining_lines.append(stripped)
            continue
        if not isinstance(parsed, dict):
            remaining_lines.append(stripped)
            continue

        organ = str(parsed.get("organ") or "").strip()
        error_type = str(parsed.get("error_type") or "").strip()
        error_text = str(parsed.get("error") or "")
        is_mod_not_found = (
            error_type == "ModuleNotFoundError"
            or "ModuleNotFoundError" in error_text
            or "No module named" in error_text
        )

        if organ in organs_map and is_mod_not_found:
            req_mods = _resolve_organ_modules(parsed, organs_map)
            ok = _check_parity(req_mods)
            if ok:
                archived = dict(parsed)
                archived["healed_utc"] = healed_utc
                archived["heal_reason"] = "post_multi_python_upgrade_parity_verified"
                archived["verified_modules"] = list(req_mods)
                archived["parity_ok"] = True
                archived["heal_sha384"] = _canonical_sha384(archived)
                healed_rows.append(archived)
                for mod in req_mods:
                    if mod not in seen_verified:
                        seen_verified.add(mod)
                        verified_modules.append(mod)
                continue
            all_checked_ok = False

        remaining_lines.append(stripped)

    if healed_rows:
        # Append archive BEFORE rewriting active file so a crash never drops rows.
        _atomic_append_jsonl(resolved_healed, healed_rows)
        _atomic_write_lines(resolved_degraded, remaining_lines)

    return DegradedOrganHealReceipt(
        healed_utc=healed_utc,
        healed_count=len(healed_rows),
        remaining_count=len(remaining_lines),
        verified_modules=verified_modules,
        parity_ok=all_checked_ok,
        healed_rows=healed_rows,
    )


def run_multi_python_upgrade_with_lock(
    ops_dir: Path | str | None,
    python_executables: Sequence[str | Path],
    upgrade_fn: Callable[[str], Any],
    *,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    auto_resolve: bool = True,
    parity_verifier: Callable[..., Any] | None = None,
    degraded_path: Path | str | None = None,
    healed_path: Path | str | None = None,
    pid: int | None = None,
) -> MultiPythonUpgradeLockReport:
    """Run ``upgrade_fn(exe)`` across interpreters under a single refreshed lock.

    Holds ``<ops_dir>/.upgrade_in_progress.lock`` across the entire loop,
    refreshes TTL before each interpreter step, records whether the lock was
    observed active during every step, and always releases the lock on exit
    (even when an interpreter step raises).
    """
    executables = [str(exe) for exe in python_executables]
    steps: list[InterpreterUpgradeStepResult] = []
    lock_refreshes = 0
    lock_held_all = True
    succeeded_count = 0

    with upgrade_in_progress_lock(ops_dir, ttl_seconds=ttl_seconds, pid=pid):
        for exe in executables:
            refreshed = (
                refresh_upgrade_lock(ops_dir, ttl_seconds=ttl_seconds, pid=pid)
                is not None
            )
            if refreshed:
                lock_refreshes += 1
            held = is_upgrade_in_progress(ops_dir) if ops_dir is not None else False
            if ops_dir is not None and not held:
                lock_held_all = False
            try:
                upgrade_fn(exe)
            except Exception as exc:  # noqa: BLE001
                steps.append(
                    InterpreterUpgradeStepResult(
                        executable=exe,
                        succeeded=False,
                        lock_held=held,
                        lock_refreshed=refreshed,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
            else:
                succeeded_count += 1
                steps.append(
                    InterpreterUpgradeStepResult(
                        executable=exe,
                        succeeded=True,
                        lock_held=held,
                        lock_refreshed=refreshed,
                    )
                )

    lock_released = not is_upgrade_in_progress(ops_dir) if ops_dir is not None else True

    heal_receipt: DegradedOrganHealReceipt | None = None
    if auto_resolve and (ops_dir is not None or (degraded_path and healed_path)):
        heal_receipt = auto_resolve_degraded_organs(
            ops_dir=ops_dir,
            degraded_path=degraded_path,
            healed_path=healed_path,
            python_executables=executables if executables else None,
            parity_verifier=parity_verifier,
        )

    return MultiPythonUpgradeLockReport(
        interpreters_attempted=len(executables),
        interpreters_succeeded=succeeded_count,
        lock_held_during_all_steps=lock_held_all,
        lock_refreshes=lock_refreshes,
        lock_released_on_exit=lock_released,
        steps=steps,
        heal_receipt=heal_receipt,
    )
