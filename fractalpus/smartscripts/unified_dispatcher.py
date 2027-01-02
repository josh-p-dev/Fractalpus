"""Unified SmartScript dispatcher & pack dormancy reachability auditor.

Routes three SmartScript formats through one execution and receipt contract:
1. ``compiled_skill``: compiled Fleet-Ops / store SmartScripts.
2. ``declarative_v2``: declarative ``smartscript.v2`` / ``smartscript.v2.1`` JSON packs.
3. ``ops_pack``: Python ``ops_pack`` bundle skills.

Pure Python 3.10+ stdlib. Fail-closed on unknown pack IDs, alias cycles,
missing required inputs, and broken/quarantined packs.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    execute_bundled_pack,
    load_declarative_pack,
    validate_pack_manifest,
)
from fractalpus.smartscripts.receipt_attribution_gate import (
    UNKNOWN_SKILL_ID_MARKERS,
    resolve_canonical_skill_id,
)

__all__ = [
    "DORMANCY_STATES",
    "PACK_FORMATS",
    "PackDescriptor",
    "UnifiedDispatchReceipt",
    "UnifiedSmartScriptDispatcher",
    "audit_pack_reachability",
]

PACK_FORMATS: frozenset[str] = frozenset({"compiled_skill", "declarative_v2", "ops_pack", "depot_uri"})
DORMANCY_STATES: frozenset[str] = frozenset(
    {"active", "runnable_dormant", "broken", "quarantined"}
)
ERROR_PACK_NOT_FOUND_OR_CYCLE = "pack_not_found_or_cycle"
ERROR_MISSING_REQUIRED_INPUT = "missing_required_input"
ERROR_INVALID_INPUTS = "invalid_inputs"
ERROR_PACK_QUARANTINED = "pack_quarantined"
ERROR_PACK_BROKEN = "pack_broken"
ERROR_EXECUTION_FAILED = "execution_failed"


@dataclass(frozen=True)
class PackDescriptor:
    """Normalized metadata for a discoverable SmartScript pack of any format."""

    pack_id: str
    pack_format: str
    source: str = ""
    path: Path | None = None
    aliases: tuple[str, ...] = ()
    alias_of: str = ""
    required_inputs: tuple[str, ...] = ()
    quarantined: bool = False
    quarantine_reason: str = ""
    broken: bool = False
    broken_reason: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)
    handler: Callable[..., Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "pack_format": self.pack_format,
            "source": self.source,
            "path": str(self.path) if self.path is not None else "",
            "aliases": list(self.aliases),
            "alias_of": self.alias_of,
            "required_inputs": list(self.required_inputs),
            "quarantined": self.quarantined,
            "quarantine_reason": self.quarantine_reason,
            "broken": self.broken,
            "broken_reason": self.broken_reason,
        }


@dataclass(frozen=True)
class UnifiedDispatchReceipt:
    """Canonical execution receipt emitted by ``UnifiedSmartScriptDispatcher.run``."""

    ok: bool
    skill_id: str
    requested_id: str
    pack_format: str
    status: str
    error_code: str = ""
    error: str = ""
    dry_run: bool = False
    latency_ms: float = 0.0
    tokens_used: int = 0
    output: dict[str, Any] = field(default_factory=dict)
    skill_id_source: str = "explicit_skill_id"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "success": self.ok,
            "skill_id": self.skill_id,
            "requested_id": self.requested_id,
            "pack_format": self.pack_format,
            "status": self.status,
            "error_code": self.error_code,
            "error": self.error,
            "dry_run": self.dry_run,
            "latency_ms": self.latency_ms,
            "tokens_used": self.tokens_used,
            "output": dict(self.output),
            "skill_id_source": self.skill_id_source,
        }


def _extract_required_inputs(manifest: Mapping[str, Any]) -> tuple[str, ...]:
    schema = manifest.get("input_schema")
    required: list[str] = []
    if isinstance(schema, Sequence) and not isinstance(schema, (str, bytes)):
        for item in schema:
            if isinstance(item, Mapping) and bool(item.get("required", False)):
                name = str(item.get("name") or "").strip()
                if name:
                    required.append(name)
    return tuple(required)


def _normalize_skill_id(
    candidate: str | None,
    *,
    fallback_id: str,
    result_payload: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Guarantee a non-empty, non-unknown canonical ``skill_id`` on every receipt."""
    raw = None
    if result_payload is not None:
        raw = result_payload.get("skill_id")
    resolved, source = resolve_canonical_skill_id(
        candidate if candidate and candidate.strip().lower() not in UNKNOWN_SKILL_ID_MARKERS else raw,
        receipt=result_payload,
        context={"skill_id": fallback_id},
    )
    if resolved is None or resolved.strip().lower() in UNKNOWN_SKILL_ID_MARKERS:
        cleaned_fallback = (fallback_id or "").strip()
        if cleaned_fallback and cleaned_fallback.lower() not in UNKNOWN_SKILL_ID_MARKERS:
            return cleaned_fallback, "dispatcher_canonical_id"
        return "unresolvable-pack", "dispatcher_fallback"
    return resolved, source


def _load_run_counts_from_log(receipt_log_path: Path | None) -> dict[str, int]:
    """Count attributed executions per ``skill_id`` from a JSONL receipt log."""
    if receipt_log_path is None or not receipt_log_path.is_file():
        return {}
    counts: dict[str, int] = {}
    try:
        with receipt_log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, Mapping):
                    continue
                raw_sid = row.get("skill_id")
                sid = str(raw_sid).strip() if isinstance(raw_sid, str) else ""
                if sid and sid.lower() not in UNKNOWN_SKILL_ID_MARKERS:
                    counts[sid] = counts.get(sid, 0) + 1
    except OSError:
        return {}
    return counts


class UnifiedSmartScriptDispatcher:
    """Single execution & audit entrypoint for compiled, declarative v2, and ops packs."""

    def __init__(
        self,
        *,
        store_dir: Path | str = ".ops/smartscripts",
        receipt_log_path: Path | str | None = None,
        registry: Sequence[PackDescriptor] | Mapping[str, PackDescriptor] | None = None,
        aliases: Mapping[str, str] | None = None,
        compiled_runner: Callable[[str, dict[str, Any], bool], Any] | None = None,
        declarative_runner: Callable[[PackDescriptor, dict[str, Any], bool], Any] | None = None,
        ops_runner: Callable[[str, dict[str, Any], bool], Any] | None = None,
        depot_harness_adapter: Any | None = None,
        depot_runner: Callable[[str, dict[str, Any], bool], Any] | None = None,
        discover_builtins: bool | None = None,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.receipt_log_path = (
            Path(receipt_log_path)
            if receipt_log_path is not None
            else self.store_dir / "exec_receipts.jsonl"
        )
        self._compiled_runner = compiled_runner
        self._declarative_runner = declarative_runner
        self._ops_runner = ops_runner
        self._depot_harness_adapter = depot_harness_adapter
        self._depot_runner = depot_runner
        self._explicit_aliases: dict[str, str] = {
            str(k).strip(): str(v).strip()
            for k, v in (aliases or {}).items()
            if str(k).strip() and str(v).strip()
        }
        self._explicit_registry: dict[str, PackDescriptor] | None = None
        if registry is not None:
            if isinstance(registry, Mapping):
                self._explicit_registry = {str(k): v for k, v in registry.items()}
            else:
                self._explicit_registry = {d.pack_id: d for d in registry}
        self._discover_builtins = (
            (registry is None) if discover_builtins is None else bool(discover_builtins)
        )
        self._cache: dict[str, PackDescriptor] | None = None
        self._alias_map: dict[str, str] | None = None

    def clear_cache(self) -> None:
        """Reset cached pack discovery state."""
        self._cache = None
        self._alias_map = None

    def discover(self, *, refresh: bool = False) -> dict[str, PackDescriptor]:
        """Discover and normalize all registered packs across the 3 supported formats."""
        if self._cache is not None and not refresh:
            return dict(self._cache)

        descriptors: dict[str, PackDescriptor] = {}
        alias_map: dict[str, str] = dict(self._explicit_aliases)

        if self._explicit_registry is not None:
            for key, desc in self._explicit_registry.items():
                pid = (desc.pack_id or key).strip()
                if not pid:
                    continue
                descriptors[pid] = desc
                if desc.alias_of.strip():
                    alias_map[pid] = desc.alias_of.strip()
                for alias in desc.aliases:
                    cleaned = alias.strip()
                    if cleaned:
                        alias_map[cleaned] = pid

        if self._discover_builtins:
            self._discover_compiled_skills(descriptors)
            self._discover_ops_packs(descriptors)
            self._discover_declarative_v2_packs(descriptors)

        self._cache = descriptors
        self._alias_map = alias_map
        return dict(descriptors)

    def _discover_compiled_skills(self, out: dict[str, PackDescriptor]) -> None:
        try:
            from fractalpus.smartscripts.fleet_ops import (
                FLEET_SKILL_IDS,
                get_fleet_catalog,
            )

            catalog = get_fleet_catalog()
            for sid in FLEET_SKILL_IDS:
                if sid in out:
                    continue
                spec = catalog.get(sid)
                req = (
                    tuple(p.name for p in spec.input_schema if p.required)
                    if spec is not None
                    else ()
                )
                out[sid] = PackDescriptor(
                    pack_id=sid,
                    pack_format="compiled_skill",
                    source="fleet_ops",
                    required_inputs=req,
                )
        except Exception:  # noqa: BLE001
            return

    def _discover_ops_packs(self, out: dict[str, PackDescriptor]) -> None:
        try:
            from fractalpus.smartscripts.ops_pack import OPS_SMARTSCRIPT_IDS

            for sid in OPS_SMARTSCRIPT_IDS:
                if sid in out:
                    continue
                out[sid] = PackDescriptor(
                    pack_id=sid,
                    pack_format="ops_pack",
                    source="ops_pack",
                )
        except Exception:  # noqa: BLE001
            return

    def _discover_declarative_v2_packs(self, out: dict[str, PackDescriptor]) -> None:
        try:
            discovered = discover_declarative_packs()
        except FileNotFoundError:
            return
        for pid, path in discovered.items():
            if pid in out:
                continue
            try:
                manifest = load_declarative_pack(pid)
                validation = validate_pack_manifest(manifest)
                broken = not bool(validation.get("ok"))
                broken_reason = (
                    "" if not broken else str(validation.get("error") or validation.get("error_code"))
                )
                out[pid] = PackDescriptor(
                    pack_id=pid,
                    pack_format="declarative_v2",
                    source="pack_loader",
                    path=path,
                    required_inputs=_extract_required_inputs(manifest),
                    quarantined=bool(manifest.get("quarantined", False)),
                    quarantine_reason=str(manifest.get("quarantine_reason") or ""),
                    broken=broken,
                    broken_reason=broken_reason,
                    manifest=manifest,
                )
            except Exception as exc:  # noqa: BLE001
                out[pid] = PackDescriptor(
                    pack_id=pid,
                    pack_format="declarative_v2",
                    source="pack_loader",
                    path=path,
                    broken=True,
                    broken_reason=f"failed_to_load_manifest: {exc}",
                )

    def resolve_pack(self, pack_id: str) -> tuple[PackDescriptor | None, str]:
        """Resolve ``pack_id`` (following aliases) with fail-closed cycle detection.

        Returns ``(descriptor, "")`` on success or ``(None, error_message)`` on
        unknown pack ID or alias cycle.
        """
        if not isinstance(pack_id, str) or not pack_id.strip():
            return None, "pack_id must be a non-empty string"

        descriptors = self.discover()
        alias_map = self._alias_map or {}
        current = pack_id.strip()
        visited: list[str] = []
        seen: set[str] = set()

        while True:
            if current in seen:
                cycle = " -> ".join([*visited, current])
                return None, f"alias cycle detected: {cycle}"
            seen.add(current)
            visited.append(current)

            target = alias_map.get(current)
            if target is not None:
                current = target
                continue

            desc = descriptors.get(current)
            if desc is not None:
                if desc.alias_of.strip():
                    current = desc.alias_of.strip()
                    continue
                return desc, ""
            if current.startswith("depot://"):
                return (
                    PackDescriptor(
                        pack_id=current,
                        pack_format="depot_uri",
                        source="depot_harness_bridge",
                    ),
                    "",
                )
            return None, f"unknown pack_id: {pack_id!r}"

    def _emit_receipt(self, receipt: UnifiedDispatchReceipt, *, persist: bool) -> UnifiedDispatchReceipt:
        if persist and self.receipt_log_path is not None:
            try:
                self.receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.receipt_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(receipt.to_dict(), sort_keys=True) + "\n")
            except OSError:
                pass
        return receipt

    def run(
        self,
        pack_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        dry_run: bool = False,
        persist_receipt: bool = False,
    ) -> UnifiedDispatchReceipt:
        """Execute a pack of any format through one normalized, fail-closed contract."""
        started = time.perf_counter()
        requested = pack_id.strip() if isinstance(pack_id, str) else str(pack_id)

        desc, resolve_err = self.resolve_pack(requested)
        if desc is None:
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            safe_id = requested if requested and requested.lower() not in UNKNOWN_SKILL_ID_MARKERS else "unknown-request"
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=safe_id,
                requested_id=requested,
                pack_format="unknown",
                status="failed",
                error_code=ERROR_PACK_NOT_FOUND_OR_CYCLE,
                error=resolve_err,
                dry_run=bool(dry_run),
                latency_ms=elapsed,
                skill_id_source="dispatcher_error",
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        if inputs is None:
            run_inputs: dict[str, Any] = {}
        elif isinstance(inputs, Mapping):
            run_inputs = dict(inputs)
        else:
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=desc.pack_id,
                requested_id=requested,
                pack_format=desc.pack_format,
                status="failed",
                error_code=ERROR_INVALID_INPUTS,
                error=f"inputs must be a mapping, got {type(inputs).__name__}",
                dry_run=bool(dry_run),
                latency_ms=elapsed,
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        if desc.quarantined:
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            reason = desc.quarantine_reason or f"pack {desc.pack_id!r} is quarantined"
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=desc.pack_id,
                requested_id=requested,
                pack_format=desc.pack_format,
                status="quarantined",
                error_code=ERROR_PACK_QUARANTINED,
                error=reason,
                dry_run=bool(dry_run),
                latency_ms=elapsed,
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        if desc.broken:
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            reason = desc.broken_reason or f"pack {desc.pack_id!r} failed validation"
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=desc.pack_id,
                requested_id=requested,
                pack_format=desc.pack_format,
                status="broken",
                error_code=ERROR_PACK_BROKEN,
                error=reason,
                dry_run=bool(dry_run),
                latency_ms=elapsed,
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        missing = [
            req
            for req in desc.required_inputs
            if req not in run_inputs or run_inputs[req] is None or run_inputs[req] == ""
        ]
        if missing:
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=desc.pack_id,
                requested_id=requested,
                pack_format=desc.pack_format,
                status="failed",
                error_code=ERROR_MISSING_REQUIRED_INPUT,
                error=f"missing required input(s): {', '.join(missing)}",
                dry_run=bool(dry_run),
                latency_ms=elapsed,
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        effective_dry_run = bool(dry_run) or (run_inputs.get("dry_run") is True)
        try:
            raw_result = self._execute_descriptor(desc, run_inputs, effective_dry_run)
        except Exception as exc:  # noqa: BLE001
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            receipt = UnifiedDispatchReceipt(
                ok=False,
                skill_id=desc.pack_id,
                requested_id=requested,
                pack_format=desc.pack_format,
                status="failed",
                error_code=ERROR_EXECUTION_FAILED,
                error=f"{type(exc).__name__}: {exc}",
                dry_run=effective_dry_run,
                latency_ms=elapsed,
            )
            return self._emit_receipt(receipt, persist=persist_receipt)

        payload = _coerce_result_payload(raw_result)
        ok = _extract_ok(payload, raw_result)
        skill_id, skill_id_source = _normalize_skill_id(
            desc.pack_id,
            fallback_id=desc.pack_id,
            result_payload=payload,
        )
        elapsed = round((time.perf_counter() - started) * 1000.0, 3)
        tokens_used = int(payload.get("tokens_used", 0) or 0) if isinstance(payload.get("tokens_used"), (int, float)) else 0
        error_code = "" if ok else str(payload.get("error_code") or ERROR_EXECUTION_FAILED)
        error_msg = "" if ok else str(payload.get("error") or payload.get("fallback_reason") or "pack execution failed")

        receipt = UnifiedDispatchReceipt(
            ok=ok,
            skill_id=skill_id,
            requested_id=requested,
            pack_format=desc.pack_format,
            status="ok" if ok else "failed",
            error_code=error_code,
            error=error_msg,
            dry_run=effective_dry_run,
            latency_ms=elapsed,
            tokens_used=tokens_used,
            output=payload,
            skill_id_source=skill_id_source,
        )
        return self._emit_receipt(receipt, persist=persist_receipt)

    def _execute_descriptor(
        self,
        desc: PackDescriptor,
        run_inputs: dict[str, Any],
        dry_run: bool,
    ) -> Any:
        if desc.handler is not None:
            return desc.handler(desc.pack_id, run_inputs, dry_run)

        if desc.pack_format == "compiled_skill":
            if self._compiled_runner is not None:
                return self._compiled_runner(desc.pack_id, run_inputs, dry_run)
            from fractalpus.smartscripts.fleet_ops import run_fleet_script

            return run_fleet_script(
                desc.pack_id,
                run_inputs,
                store_dir=self.store_dir,
                dry_run=dry_run,
            )

        if desc.pack_format == "declarative_v2":
            if self._declarative_runner is not None:
                return self._declarative_runner(desc, run_inputs, dry_run)
            pack_path = desc.path or Path(f"{desc.pack_id}.smartscript.json")
            manifest = desc.manifest or load_declarative_pack(desc.pack_id)
            return execute_bundled_pack(pack_path, manifest, inputs=run_inputs, dry_run=dry_run)

        if desc.pack_format == "ops_pack":
            if self._ops_runner is not None:
                return self._ops_runner(desc.pack_id, run_inputs, dry_run)
            from fractalpus.smartscripts.ops_pack import run_ops_pack_skill

            kwargs = dict(run_inputs)
            if dry_run:
                kwargs.setdefault("dry_run", True)
            return run_ops_pack_skill(desc.pack_id, **kwargs)

        if desc.pack_format == "depot_uri":
            if self._depot_runner is not None:
                return self._depot_runner(desc.pack_id, run_inputs, dry_run)
            from fractalpus.smartscripts.depot_harness_bridge import dispatch_depot_uri

            return dispatch_depot_uri(
                desc.pack_id,
                run_inputs,
                dry_run=dry_run,
                harness_adapter=self._depot_harness_adapter,
            )

        raise ValueError(f"Unsupported pack_format: {desc.pack_format!r}")

    def audit_pack_reachability(
        self,
        *,
        run_counts: Mapping[str, int] | None = None,
        receipt_log_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Classify every discovered pack deterministically with remediation reasons."""
        descriptors = self.discover()
        if run_counts is not None:
            counts_map = {str(k): max(0, int(v)) for k, v in run_counts.items()}
        else:
            log_path = Path(receipt_log_path) if receipt_log_path is not None else self.receipt_log_path
            counts_map = _load_run_counts_from_log(log_path)

        totals: dict[str, int] = {
            "active": 0,
            "runnable_dormant": 0,
            "broken": 0,
            "quarantined": 0,
        }
        entries: list[dict[str, Any]] = []

        for pid in sorted(descriptors):
            desc = descriptors[pid]
            if desc.alias_of.strip():
                continue
            run_count = int(counts_map.get(pid, 0))
            status, remediation = _classify_pack_status(desc, run_count)
            totals[status] += 1
            entries.append(
                {
                    "pack_id": pid,
                    "pack_format": desc.pack_format,
                    "status": status,
                    "run_count": run_count,
                    "source": desc.source,
                    "remediation": remediation,
                }
            )

        total_packs = len(entries)
        dormant_ratio = round(totals["runnable_dormant"] / total_packs, 4) if total_packs else 0.0
        return {
            "total_packs": total_packs,
            "counts": totals,
            "dormancy_ratio": dormant_ratio,
            "packs": entries,
        }


def _classify_pack_status(desc: PackDescriptor, run_count: int) -> tuple[str, str]:
    if desc.quarantined:
        reason = desc.quarantine_reason.strip() or "operator_quarantine"
        return "quarantined", f"Quarantined ({reason}); clear quarantine flag after root-cause fix."
    if desc.broken:
        reason = desc.broken_reason.strip() or "manifest_or_entrypoint_invalid"
        return "broken", f"Broken ({reason}); repair manifest/entrypoint and re-run validation."
    if desc.pack_format not in PACK_FORMATS:
        return (
            "broken",
            f"Broken (unsupported pack_format={desc.pack_format!r}); register as compiled_skill, declarative_v2, or ops_pack.",
        )
    if run_count > 0:
        return "active", "Reachable and actively exercised; monitor receipts for regressions."
    return (
        "runnable_dormant",
        f"Runnable with 0 live runs; wire callers to UnifiedSmartScriptDispatcher.run({desc.pack_id!r}, ...).",
    )


def _coerce_result_payload(raw_result: Any) -> dict[str, Any]:
    if isinstance(raw_result, Mapping):
        return dict(raw_result)
    if hasattr(raw_result, "to_dict") and callable(raw_result.to_dict):
        data = raw_result.to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    return {"result": raw_result}


def _extract_ok(payload: Mapping[str, Any], raw_result: Any) -> bool:
    if isinstance(payload.get("ok"), bool):
        return bool(payload["ok"])
    if isinstance(payload.get("success"), bool):
        return bool(payload["success"])
    if hasattr(raw_result, "success"):
        return bool(raw_result.success)
    return True


def audit_pack_reachability(
    *,
    store_dir: Path | str = ".ops/smartscripts",
    receipt_log_path: Path | str | None = None,
    registry: Sequence[PackDescriptor] | Mapping[str, PackDescriptor] | None = None,
    run_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Convenience helper running ``UnifiedSmartScriptDispatcher.audit_pack_reachability``."""
    dispatcher = UnifiedSmartScriptDispatcher(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
        registry=registry,
    )
    return dispatcher.audit_pack_reachability(run_counts=run_counts, receipt_log_path=receipt_log_path)
