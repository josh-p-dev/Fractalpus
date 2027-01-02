"""Self-healing reconciler for persisted degraded organ entries.

Probes recorded degraded organ modules via ``importlib.import_module``,
clears stale entries that now import cleanly, refreshes diagnostics on
entries that still fail, and persists updates atomically.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.epistemic.phantom_completion_detector import (
    PhantomCompletionFinding,
    detect_phantom_completions,
    extract_receipt_components,
)
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "DegradedOrganReconcileReport",
    "OrganHealProbeResult",
    "reconcile_degraded_organs",
]

ProbeStatus = Literal["healed", "still_degraded", "degraded_phantom"]

_INLINE_RECEIPT_KEYS = ("done_receipt", "diff_stats", "test_receipt")
_RECEIPT_CONTAINER_KEYS = ("receipt", "receipts")
_RECEIPT_PATH_KEYS = (
    "receipt_path",
    "done_receipt_path",
    "diff_stats_path",
    "test_receipt_path",
)
_CONVENTION_RECEIPT_DIRS = ("receipts", "organ_receipts")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OrganHealProbeResult:
    """Outcome of probing a single degraded organ entry."""

    organ_id: str
    module_path: str
    status: ProbeStatus
    cleared: bool
    checked_utc: str
    exception_type: str | None = None
    exception_message: str | None = None
    previous_error: str | None = None
    phantom_findings: tuple[PhantomCompletionFinding, ...] = ()
    recovery_steps: tuple[str, ...] = ()
    receipt_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe result to a JSON-compatible dictionary."""
        return {
            "organ_id": self.organ_id,
            "module_path": self.module_path,
            "status": self.status,
            "cleared": self.cleared,
            "checked_utc": self.checked_utc,
            "exception_type": self.exception_type,
            "exception_message": self.exception_message,
            "previous_error": self.previous_error,
            "phantom_findings": [item.to_dict() for item in self.phantom_findings],
            "recovery_steps": list(self.recovery_steps),
            "receipt_source": self.receipt_source,
        }


@dataclass(frozen=True)
class DegradedOrganReconcileReport:
    """Aggregate report returned by ``reconcile_degraded_organs``."""

    state_path: str
    checked_utc: str
    total_checked: int
    healed_count: int
    still_degraded_count: int
    results: tuple[OrganHealProbeResult, ...]
    persisted: bool
    phantom_degraded_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize reconcile report to a JSON-compatible dictionary."""
        return {
            "state_path": self.state_path,
            "checked_utc": self.checked_utc,
            "total_checked": self.total_checked,
            "healed_count": self.healed_count,
            "still_degraded_count": self.still_degraded_count,
            "phantom_degraded_count": self.phantom_degraded_count,
            "results": [item.to_dict() for item in self.results],
            "persisted": self.persisted,
        }


def _extract_previous_error(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    for key in ("exception_message", "error", "reason", "last_error"):
        val = entry.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _resolve_module_path(organ_id: str, entry: Any) -> str:
    if isinstance(entry, dict):
        for key in ("module_path", "module", "import_path"):
            val = entry.get(key)
            if isinstance(val, str) and val:
                return val
    elif isinstance(entry, str) and entry:
        return entry
    return organ_id


def _resolve_receipt_path(base_dir: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    return candidate if candidate.is_absolute() else base_dir / candidate


def _load_json_mapping(
    file_path: Path,
    *,
    label: str,
) -> tuple[dict[str, Any] | None, PhantomCompletionFinding | None]:
    try:
        raw_text = file_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        return None, PhantomCompletionFinding(
            kind="unverifiable_receipt",
            severity="high",
            evidence=(
                f"Failed to read {label} at {file_path}: {type(exc).__name__}: {exc}"
            ),
            remediation=(
                f"Restore valid JSON receipt data at {file_path} and re-run "
                "reconcile_degraded_organs before clearing this organ."
            ),
        )
    if not isinstance(parsed, Mapping):
        return None, PhantomCompletionFinding(
            kind="unverifiable_receipt",
            severity="high",
            evidence=f"Expected JSON object in {label} at {file_path}, got {type(parsed).__name__}",
            remediation=(
                f"Replace {file_path} with a valid receipt JSON object containing "
                "done_receipt, diff_stats, and test_receipt evidence."
            ),
        )
    return dict(parsed), None


def _discover_convention_receipt_path(base_dir: Path, organ_id: str) -> Path | None:
    if not organ_id or any(sep in organ_id for sep in ("/", "\\", "..")):
        return None
    for subdir in _CONVENTION_RECEIPT_DIRS:
        candidate = base_dir / subdir / f"{organ_id}.json"
        if candidate.is_file():
            return candidate
    return None


def _audit_organ_phantom_completion(
    organ_id: str,
    module_path: str,
    entry: Any,
    base_dir: Path,
    organ_receipts: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[tuple[PhantomCompletionFinding, ...], str | None]:
    """Audit an organ's completion receipts if any are supplied or discovered.

    Returns ``(findings, receipt_source)``. When no receipt evidence is attached
    or discovered for a legacy entry, returns ``((), None)``.
    """
    explicit_source: str | None = None
    bundle: Mapping[str, Any] | None = None
    if organ_receipts is not None:
        if organ_id in organ_receipts:
            bundle = organ_receipts[organ_id]
            explicit_source = f"organ_receipts:{organ_id}"
        elif module_path in organ_receipts:
            bundle = organ_receipts[module_path]
            explicit_source = f"organ_receipts:{module_path}"

    entry_dict = entry if isinstance(entry, Mapping) else {}
    if bundle is None:
        for container_key in _RECEIPT_CONTAINER_KEYS:
            container = entry_dict.get(container_key)
            if isinstance(container, Mapping):
                bundle = container
                explicit_source = f"entry.{container_key}"
                break

    has_inline = any(isinstance(entry_dict.get(key), Mapping) for key in _INLINE_RECEIPT_KEYS)
    has_paths = any(isinstance(entry_dict.get(key), str) and entry_dict[key].strip() for key in _RECEIPT_PATH_KEYS)

    done_receipt: dict[str, Any] = {}
    diff_stats: dict[str, Any] = {}
    test_receipt: dict[str, Any] = {}
    unverifiable: list[PhantomCompletionFinding] = []
    sources: list[str] = []

    if bundle is not None:
        done_receipt, diff_stats, test_receipt = extract_receipt_components(bundle)
        if explicit_source:
            sources.append(explicit_source)
    elif has_inline:
        if isinstance(entry_dict.get("done_receipt"), Mapping):
            done_receipt = dict(entry_dict["done_receipt"])
        if isinstance(entry_dict.get("diff_stats"), Mapping):
            diff_stats = dict(entry_dict["diff_stats"])
        if isinstance(entry_dict.get("test_receipt"), Mapping):
            test_receipt = dict(entry_dict["test_receipt"])
        sources.append("entry.inline")

    if has_paths:
        raw_bundle_path = entry_dict.get("receipt_path")
        if isinstance(raw_bundle_path, str) and raw_bundle_path.strip():
            resolved = _resolve_receipt_path(base_dir, raw_bundle_path.strip())
            sources.append(str(resolved))
            loaded, err = _load_json_mapping(resolved, label="receipt_path")
            if err is not None:
                unverifiable.append(err)
            elif loaded is not None:
                b_done, b_diff, b_test = extract_receipt_components(loaded)
                done_receipt = b_done
                diff_stats = b_diff
                test_receipt = b_test

        for field_key, target_name in (
            ("done_receipt_path", "done_receipt"),
            ("diff_stats_path", "diff_stats"),
            ("test_receipt_path", "test_receipt"),
        ):
            raw_path = entry_dict.get(field_key)
            if isinstance(raw_path, str) and raw_path.strip():
                resolved = _resolve_receipt_path(base_dir, raw_path.strip())
                sources.append(str(resolved))
                loaded, err = _load_json_mapping(resolved, label=field_key)
                if err is not None:
                    unverifiable.append(err)
                elif loaded is not None:
                    if target_name == "done_receipt":
                        done_receipt = loaded
                    elif target_name == "diff_stats":
                        diff_stats = loaded
                    else:
                        test_receipt = loaded
    elif bundle is None and not has_inline:
        convention_path = _discover_convention_receipt_path(base_dir, organ_id)
        if convention_path is None:
            return (), None
        sources.append(str(convention_path))
        loaded, err = _load_json_mapping(convention_path, label="organ_receipt")
        if err is not None:
            unverifiable.append(err)
        elif loaded is not None:
            done_receipt, diff_stats, test_receipt = extract_receipt_components(loaded)

    receipt_source = ", ".join(dict.fromkeys(sources)) if sources else None
    if unverifiable:
        return tuple(unverifiable), receipt_source

    if not done_receipt:
        return (
            PhantomCompletionFinding(
                kind="unverifiable_receipt",
                severity="high",
                evidence=(
                    f"Receipt source {receipt_source!r} for organ {organ_id!r} "
                    "is missing a done_receipt payload"
                ),
                remediation=(
                    "Attach a verifiable done_receipt with matching diff_stats and "
                    "test_receipt before clearing this organ."
                ),
            ),
        ), receipt_source

    findings = detect_phantom_completions(done_receipt, diff_stats, test_receipt)
    return tuple(findings), receipt_source


def _build_recovery_steps(
    organ_id: str,
    findings: tuple[PhantomCompletionFinding, ...],
) -> tuple[str, ...]:
    steps: list[str] = [
        f"Keep organ {organ_id!r} quarantined until verifiable diff and test receipts pass."
    ]
    for finding in findings:
        if finding.remediation not in steps:
            steps.append(finding.remediation)
    return tuple(steps)


def _probe_organ(
    organ_id: str,
    module_path: str,
    previous_error: str | None,
    checked_utc: str,
    *,
    entry: Any = None,
    base_dir: Path | None = None,
    organ_receipts: Mapping[str, Mapping[str, Any]] | None = None,
) -> OrganHealProbeResult:
    try:
        importlib.import_module(module_path)
    except Exception as exc:  # noqa: BLE001
        return OrganHealProbeResult(
            organ_id=organ_id,
            module_path=module_path,
            status="still_degraded",
            cleared=False,
            checked_utc=checked_utc,
            exception_type=type(exc).__name__,
            exception_message=str(exc),
            previous_error=previous_error,
        )

    if base_dir is not None:
        phantom_findings, receipt_source = _audit_organ_phantom_completion(
            organ_id,
            module_path,
            entry,
            base_dir,
            organ_receipts,
        )
        if phantom_findings:
            summary = "; ".join(f"{item.kind}: {item.evidence}" for item in phantom_findings)
            return OrganHealProbeResult(
                organ_id=organ_id,
                module_path=module_path,
                status="degraded_phantom",
                cleared=False,
                checked_utc=checked_utc,
                exception_type="PhantomCompletionDetected",
                exception_message=summary,
                previous_error=previous_error,
                phantom_findings=phantom_findings,
                recovery_steps=_build_recovery_steps(organ_id, phantom_findings),
                receipt_source=receipt_source,
            )
        return OrganHealProbeResult(
            organ_id=organ_id,
            module_path=module_path,
            status="healed",
            cleared=True,
            checked_utc=checked_utc,
            previous_error=previous_error,
            receipt_source=receipt_source,
        )

    return OrganHealProbeResult(
        organ_id=organ_id,
        module_path=module_path,
        status="healed",
        cleared=True,
        checked_utc=checked_utc,
        previous_error=previous_error,
    )


def _updated_entry(
    entry: Any,
    organ_id: str,
    module_path: str,
    result: OrganHealProbeResult,
) -> dict[str, Any]:
    updated = dict(entry) if isinstance(entry, dict) else {"organ_id": organ_id, "module_path": module_path}
    updated["status"] = result.status
    updated["exception_type"] = result.exception_type
    updated["exception_message"] = result.exception_message
    updated["last_probed_utc"] = result.checked_utc
    if result.status == "degraded_phantom":
        updated["quarantined"] = True
        updated["phantom_findings"] = [item.to_dict() for item in result.phantom_findings]
        updated["recovery_steps"] = list(result.recovery_steps)
        if result.receipt_source is not None:
            updated["receipt_source"] = result.receipt_source
    return updated


def reconcile_degraded_organs(
    state_path: Path | str,
    *,
    entries_key: str = "degraded_organs",
    dry_run: bool = False,
    organ_receipts: Mapping[str, Mapping[str, Any]] | None = None,
) -> DegradedOrganReconcileReport:
    """Probe persisted degraded organ entries and reconcile state on disk.

    Args:
        state_path: Path to the JSON state file containing degraded organs.
        entries_key: Top-level JSON key holding degraded organ entries as
            either a ``dict[str, Any]`` or a ``list[Any]`` of dicts/strings.
        dry_run: When True, probe all entries without writing back to disk.
        organ_receipts: Optional mapping of ``organ_id`` (or ``module_path``)
            to receipt bundles audited via ``detect_phantom_completions``.

    Returns:
        A ``DegradedOrganReconcileReport`` summarizing probe outcomes.
    """
    path = Path(state_path)
    base_dir = path.parent
    checked_utc = _utc_now_iso()
    if not path.exists():
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
            phantom_degraded_count=0,
        )

    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
            phantom_degraded_count=0,
        )

    raw_entries = state.get(entries_key)
    results: list[OrganHealProbeResult] = []
    healed_count = 0
    still_degraded_count = 0
    phantom_degraded_count = 0

    if isinstance(raw_entries, dict):
        remaining_dict: dict[str, Any] = {}
        for organ_id, entry in raw_entries.items():
            key = str(organ_id)
            module_path = _resolve_module_path(key, entry)
            previous_error = _extract_previous_error(entry)
            result = _probe_organ(
                key,
                module_path,
                previous_error,
                checked_utc,
                entry=entry,
                base_dir=base_dir,
                organ_receipts=organ_receipts,
            )
            results.append(result)
            if result.cleared:
                healed_count += 1
            else:
                still_degraded_count += 1
                if result.status == "degraded_phantom":
                    phantom_degraded_count += 1
                remaining_dict[key] = _updated_entry(entry, key, module_path, result)
        state[entries_key] = remaining_dict
    elif isinstance(raw_entries, list):
        remaining_list: list[Any] = []
        for entry in raw_entries:
            if isinstance(entry, dict):
                organ_id = str(
                    entry.get("organ_id")
                    or entry.get("module_path")
                    or entry.get("module")
                    or ""
                )
            elif isinstance(entry, str):
                organ_id = entry
            else:
                remaining_list.append(entry)
                continue
            module_path = _resolve_module_path(organ_id, entry)
            previous_error = _extract_previous_error(entry)
            result = _probe_organ(
                organ_id,
                module_path,
                previous_error,
                checked_utc,
                entry=entry,
                base_dir=base_dir,
                organ_receipts=organ_receipts,
            )
            results.append(result)
            if result.cleared:
                healed_count += 1
            else:
                still_degraded_count += 1
                if result.status == "degraded_phantom":
                    phantom_degraded_count += 1
                remaining_list.append(_updated_entry(entry, organ_id, module_path, result))
        state[entries_key] = remaining_list
    else:
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
            phantom_degraded_count=0,
        )

    persisted = False
    if not dry_run:
        atomic_write_json(path, state)
        persisted = True

    return DegradedOrganReconcileReport(
        state_path=str(path),
        checked_utc=checked_utc,
        total_checked=len(results),
        healed_count=healed_count,
        still_degraded_count=still_degraded_count,
        results=tuple(results),
        persisted=persisted,
        phantom_degraded_count=phantom_degraded_count,
    )
