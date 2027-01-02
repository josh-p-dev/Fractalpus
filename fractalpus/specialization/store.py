"""Atomic JSONL persistence store for specialization receipts, outcomes, overlays, and squads.

Layer 4 (store) in the ``fractalpus.specialization`` acyclic DAG.
May import from stdlib, L0, L1, L2, and L3. Imports ``auto_evolver`` lazily
inside mutating telemetry methods to keep the DAG strictly acyclic.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.vitals.bom_and_jsonl_compactor import (
    UTF8_BOM,
    _compact_json_object,
    _serialized_len,
)

from ._helpers import _clamp, _utc_now_iso
from ._storage import (
    _get_path_lock,
    _locked_append_jsonl,
    _locked_read_jsonl,
    _locked_rewrite_jsonl,
    _storage_file_lock,
    _strict_locked_read_jsonl,
)
from .bandit import ContextualSpecializationBandit
from .calibration import (
    compute_brier_score,
    compute_dylan_importance,
    compute_ece_10bin,
    wilson_ci_95,
)
from .constants import DEFAULT_BASELINE_COST_USD, DEFAULT_STORE_DIR
from .models import (
    RoleOutcomeEventV1,
    RoleScorecardV1,
    SelectionReceiptV1,
    SquadBlueprintV1,
)
from .worktree_store import (
    detect_repo_root_from_store_dir,
    resolve_shared_specialization_dir,
)

__all__ = [
    "SpecializationStore",
    "_recompute_scorecard",
    "compact_squads_jsonl",
    "validate_attributed_role_outcome",
]


_SQUADS_MAX_ROW_BYTES: int = 4096


def _atomic_replace_bytes(target: Path, data: bytes) -> None:
    """Atomically replace ``target`` with ``data`` via a temp file in the same directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_squads_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clamp_squad_row(
    row: Mapping[str, Any],
    max_row_bytes: int = _SQUADS_MAX_ROW_BYTES,
) -> dict[str, Any]:
    """Ensure a squad row fits within ``max_row_bytes`` UTF-8 bytes when compactly serialized."""
    raw = dict(row)
    if _serialized_len(raw) <= max_row_bytes:
        return raw
    return _compact_json_object(raw, max_row_bytes)


def compact_squads_jsonl(
    path: str | Path,
    *,
    max_row_bytes: int = _SQUADS_MAX_ROW_BYTES,
) -> dict[str, Any]:
    """Idempotently strip UTF-8 BOM and compact oversized rows in a squads JSONL file."""
    target = Path(path)
    if not target.is_file():
        return {
            "ok": True,
            "path": str(target),
            "rows_total": 0,
            "rows_compacted": 0,
            "max_row_bytes_before": 0,
            "max_row_bytes_after": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "invalid_lines": 0,
        }

    lock_cm = (
        _storage_file_lock(target)
        if _storage_file_lock is not None
        else _get_path_lock(target)
    )
    with lock_cm:
        if not target.is_file():
            return {
                "ok": True,
                "path": str(target),
                "rows_total": 0,
                "rows_compacted": 0,
                "max_row_bytes_before": 0,
                "max_row_bytes_after": 0,
                "bytes_before": 0,
                "bytes_after": 0,
                "invalid_lines": 0,
            }

        raw = target.read_bytes()
        bytes_before = len(raw)
        has_bom = raw.startswith(UTF8_BOM)
        text = (raw[len(UTF8_BOM) :] if has_bom else raw).decode("utf-8", errors="replace")

        out_lines: list[str] = []
        rows_total = 0
        rows_compacted = 0
        invalid_lines = 0
        max_before = 0
        max_after = 0
        changed = has_bom

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            rows_total += 1
            raw_line_bytes = len(stripped.encode("utf-8"))
            max_before = max(max_before, raw_line_bytes)
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                invalid_lines += 1
                max_after = max(max_after, raw_line_bytes)
                out_lines.append(stripped)
                continue

            compact_line = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
            b_compact = len(compact_line.encode("utf-8"))

            if isinstance(parsed, dict) and b_compact > max_row_bytes:
                compacted = _clamp_squad_row(parsed, max_row_bytes)
                new_line = json.dumps(compacted, separators=(",", ":"), ensure_ascii=False)
                b_after = len(new_line.encode("utf-8"))
                out_lines.append(new_line)
                max_after = max(max_after, b_after)
                rows_compacted += 1
                changed = True
            elif raw_line_bytes > max_row_bytes:
                out_lines.append(compact_line)
                max_after = max(max_after, b_compact)
                rows_compacted += 1
                changed = True
            else:
                out_lines.append(stripped)
                max_after = max(max_after, raw_line_bytes)

        if changed:
            payload = ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
            _atomic_replace_bytes(target, payload)
            bytes_after = len(payload)
        else:
            bytes_after = bytes_before

    try:
        detected_root = detect_repo_root_from_store_dir(target.parent)
        if detected_root is not None:
            from .hygiene_reconciler import reconcile_specialization_dir

            reconcile_specialization_dir(
                detected_root,
                target.parent.parent if target.parent.name == "specialization" else None,
            )
    except (OSError, ValueError, ImportError):
        return {
            "ok": True,
            "path": str(target),
            "rows_total": rows_total,
            "rows_compacted": rows_compacted,
            "max_row_bytes_before": max_before,
            "max_row_bytes_after": max_after,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "invalid_lines": invalid_lines,
        }

    return {
        "ok": True,
        "path": str(target),
        "rows_total": rows_total,
        "rows_compacted": rows_compacted,
        "max_row_bytes_before": max_before,
        "max_row_bytes_after": max_after,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "invalid_lines": invalid_lines,
    }


_BANNED_ATTRIBUTION_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("builder", "general"),
        ("worker", "general"),
        ("*", "*"),
        ("*", "general"),
    }
)


def validate_attributed_role_outcome(event: RoleOutcomeEventV1) -> None:
    """Reject unattributed or laundered (e.g. (builder, general)) RoleOutcomeEventV1 rows."""
    required_fields = (
        ("persona_pair_id", event.persona_pair_id),
        ("position_slot", event.position_slot),
        ("overlay_id", event.overlay_id),
        ("squad_id", event.squad_id),
        ("semantic_task_family", event.semantic_task_family),
    )
    for name, raw_val in required_fields:
        val = str(raw_val or "").strip()
        if not val or val == "*":
            raise ValueError(
                f"RoleOutcomeEventV1 strict attribution failed: {name!r} must be non-empty and not '*'"
            )

    sem_fam = event.semantic_task_family.strip().lower()
    if sem_fam in {"", "general", "*"}:
        raise ValueError(
            f"RoleOutcomeEventV1 strict attribution failed: semantic_task_family={event.semantic_task_family!r} is disallowed"
        )

    role_norm = str(event.role_id or "").strip().lower()
    task_norm = str(event.task_family or "").strip().lower()
    pair_norm = event.persona_pair_id.strip().lower()
    for pair in ((role_norm, task_norm), (role_norm, sem_fam), (pair_norm, sem_fam)):
        if pair in _BANNED_ATTRIBUTION_PAIRS:
            raise ValueError(
                f"RoleOutcomeEventV1 strict attribution rejected banned pair {pair!r}"
            )

    if event.utilized_behavior_verified is not True:
        raise ValueError(
            "RoleOutcomeEventV1 strict attribution failed: utilized_behavior_verified must be True"
        )


def _scorecard_key(
    item: RoleOutcomeEventV1 | RoleScorecardV1,
) -> tuple[str, ...]:
    """Return 8-tuple key for 5D-attributed items, or legacy 3-tuple key otherwise."""
    attrs = (
        str(getattr(item, "persona_pair_id", "") or "").strip(),
        str(getattr(item, "position_slot", "") or "").strip(),
        str(getattr(item, "overlay_id", "") or "").strip(),
        str(getattr(item, "squad_id", "") or "").strip(),
        str(getattr(item, "semantic_task_family", "") or "").strip(),
    )
    if all(attrs):
        return (item.role_id, item.prompt_sha256, item.task_family, *attrs)
    return (item.role_id, item.prompt_sha256, item.task_family)


def _recompute_scorecard(
    key: tuple[str, ...],
    events: Sequence[RoleOutcomeEventV1],
    *,
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> RoleScorecardV1:
    role_id, prompt_sha256, task_family = key[0], key[1], key[2]
    attr_fields: dict[str, str] = {}
    if len(key) == 8:
        attr_fields = {
            "persona_pair_id": key[3],
            "position_slot": key[4],
            "overlay_id": key[5],
            "squad_id": key[6],
            "semantic_task_family": key[7],
        }
    n_attempts = len(events)
    if n_attempts == 0:
        return RoleScorecardV1(
            role_id=role_id,
            prompt_sha256=prompt_sha256,
            task_family=task_family,
            updated_utc=_utc_now_iso(),
            **attr_fields,
        )

    n_verified = sum(1 for e in events if e.verified_pass)
    first_pass_merge_rate = sum(1 for e in events if e.first_pass_merge) / n_attempts
    ci_pass_rate = sum(1 for e in events if e.ci_passed) / n_attempts
    independent_verifier_pass_rate = (
        sum(1 for e in events if e.independent_verifier_passed) / n_attempts
    )
    mean_rework_cycles = sum(e.rework_cycles for e in events) / n_attempts
    mean_coordination_overhead_steps = (
        sum(e.coordination_overhead_steps for e in events) / n_attempts
    )
    mean_token_cost = sum(e.token_cost_usd for e in events) / n_attempts
    mean_latency_sec = sum(e.latency_sec for e in events) / n_attempts

    ci_low, ci_high = wilson_ci_95(n_verified, n_attempts)
    pairs = [
        (_clamp(e.predicted_confidence, 0.0, 1.0), bool(e.verified_pass)) for e in events
    ]
    brier = compute_brier_score(pairs)
    ece = compute_ece_10bin(pairs)
    epistemic_uncertainty = _clamp(ci_high - ci_low, 0.0, 1.0)
    utilized_verified = all(e.utilized_behavior_verified for e in events)
    saturation_flagged = n_attempts >= 10 and ci_low >= 0.90

    temp_card = RoleScorecardV1(
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        mean_token_cost=mean_token_cost,
    )
    dylan_imp = compute_dylan_importance(temp_card, baseline_pass_rate, baseline_cost_usd)

    return RoleScorecardV1(
        schema_version="1.0",
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        first_pass_merge_rate=round(first_pass_merge_rate, 6),
        ci_pass_rate=round(ci_pass_rate, 6),
        independent_verifier_pass_rate=round(independent_verifier_pass_rate, 6),
        mean_rework_cycles=round(mean_rework_cycles, 6),
        mean_coordination_overhead_steps=round(mean_coordination_overhead_steps, 6),
        mean_token_cost=round(mean_token_cost, 6),
        mean_latency_sec=round(mean_latency_sec, 6),
        wilson_ci_low=round(ci_low, 6),
        wilson_ci_high=round(ci_high, 6),
        brier_score=round(brier, 6),
        ece_10bin=round(ece, 6),
        epistemic_uncertainty=round(epistemic_uncertainty, 6),
        dylan_importance=round(dylan_imp, 6),
        utilized_behavior_verified=utilized_verified,
        saturation_flagged=saturation_flagged,
        updated_utc=_utc_now_iso(),
        **attr_fields,
    )


class SpecializationStore:
    """Atomic JSONL store for selection receipts, outcome events, scorecards, overlays, and squads."""

    def __init__(
        self,
        store_dir: Path | str = DEFAULT_STORE_DIR,
        *,
        resolve_worktree: bool = True,
        auto_evolve: bool = True,
        repo_root: Path | None = None,
    ) -> None:
        self.store_dir = resolve_shared_specialization_dir(
            store_dir,
            resolve_worktree=resolve_worktree,
        )
        self.repo_root: Path | None = (
            Path(repo_root)
            if repo_root is not None
            else detect_repo_root_from_store_dir(self.store_dir)
        )
        self.auto_evolve: bool = bool(auto_evolve)
        self.receipts_path = self.store_dir / "selection_receipts.jsonl"
        self.outcomes_path = self.store_dir / "role_outcomes.jsonl"
        self.scorecards_path = self.store_dir / "role_scorecards.jsonl"
        self.overlays_path = self.store_dir / "overlays.jsonl"
        self.squads_path = self.store_dir / "squads.jsonl"
        self.negative_ledger_path = self.store_dir / "negative_ledger.jsonl"

    def _trigger_auto_evolve_fail_open(self) -> None:
        """Lazily invoke incremental store auto-evolution without ever failing writes."""
        if not self.auto_evolve:
            return
        try:
            from .auto_evolver import maybe_auto_evolve_store

            maybe_auto_evolve_store(self)
        except Exception:  # noqa: BLE001 - telemetry writes must never fail on auto-evolve
            # Telemetry writes must never fail due to auto-evolution errors.
            return

    def record_selection_receipt(self, receipt: SelectionReceiptV1) -> Path:
        _locked_append_jsonl(self.receipts_path, receipt.to_dict())
        self._trigger_auto_evolve_fail_open()
        return self.receipts_path

    def load_receipts(self) -> list[SelectionReceiptV1]:
        rows = _strict_locked_read_jsonl(self.receipts_path)
        return [SelectionReceiptV1.from_dict(r) for r in rows]

    def load_outcomes(self) -> list[RoleOutcomeEventV1]:
        rows = _locked_read_jsonl(self.outcomes_path)
        return [RoleOutcomeEventV1.from_dict(r) for r in rows]

    def load_scorecards(self) -> dict[tuple[str, ...], RoleScorecardV1]:
        rows = _locked_read_jsonl(self.scorecards_path)
        result: dict[tuple[str, ...], RoleScorecardV1] = {}
        for row in rows:
            sc = RoleScorecardV1.from_dict(row)
            result[_scorecard_key(sc)] = sc
        return result

    def load_overlays_jsonl(self) -> list[dict[str, Any]]:
        """Load raw overlay records from overlays.jsonl (empty list if absent)."""
        return _locked_read_jsonl(self.overlays_path)

    def save_overlays_jsonl(self, records: Sequence[Mapping[str, Any]]) -> Path:
        """Atomically persist overlay records to overlays.jsonl."""
        _locked_rewrite_jsonl(self.overlays_path, [dict(r) for r in records])
        return self.overlays_path

    def _reconcile_store_dir_fail_open(self) -> None:
        """Run idempotent specialization hygiene reconciliation without failing reads."""
        if self.repo_root is None or not self.store_dir.is_dir():
            return
        try:
            from .hygiene_reconciler import reconcile_specialization_dir

            ops_dir = (
                self.store_dir.parent
                if self.store_dir.name == "specialization"
                else None
            )
            reconcile_specialization_dir(self.repo_root, ops_dir)
        except (OSError, ValueError, ImportError):
            return

    def load_squads_jsonl(self) -> list[SquadBlueprintV1]:
        """Load SquadBlueprintV1 entries from squads.jsonl (empty list if absent)."""
        self._reconcile_store_dir_fail_open()
        rows = _locked_read_jsonl(self.squads_path)
        return [SquadBlueprintV1.from_dict(r) for r in rows]

    def save_squads_jsonl(
        self, squads: Sequence[SquadBlueprintV1 | Mapping[str, Any]]
    ) -> Path:
        """Atomically persist squad blueprints to squads.jsonl with <=4KB compact rows."""
        lines: list[str] = []
        for s in squads:
            rec = _clamp_squad_row(
                s.to_dict() if isinstance(s, SquadBlueprintV1) else s,
                _SQUADS_MAX_ROW_BYTES,
            )
            lines.append(json.dumps(rec, separators=(",", ":"), ensure_ascii=False))
        payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
        lock_cm = (
            _storage_file_lock(self.squads_path)
            if _storage_file_lock is not None
            else _get_path_lock(self.squads_path)
        )
        with lock_cm:
            _atomic_replace_bytes(self.squads_path, payload)
        return self.squads_path

    def load_negative_ledger(self) -> list[dict[str, Any]]:
        """Load rejection records from negative_ledger.jsonl (empty list if absent)."""
        return _locked_read_jsonl(self.negative_ledger_path)

    def append_negative_ledger(self, record: Mapping[str, Any]) -> Path:
        """Append a single rejection record to negative_ledger.jsonl."""
        _locked_append_jsonl(self.negative_ledger_path, dict(record))
        return self.negative_ledger_path

    def ingest_outcome_event(
        self,
        event: RoleOutcomeEventV1,
        *,
        baseline_pass_rate: float = 0.5,
        baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
        strict_attribution: bool = False,
    ) -> RoleScorecardV1:
        if strict_attribution:
            validate_attributed_role_outcome(event)
        _locked_append_jsonl(self.outcomes_path, event.to_dict())

        target_key = _scorecard_key(event)
        all_outcomes = self.load_outcomes()
        matching = [e for e in all_outcomes if _scorecard_key(e) == target_key]

        updated = _recompute_scorecard(
            target_key,
            matching,
            baseline_pass_rate=baseline_pass_rate,
            baseline_cost_usd=baseline_cost_usd,
        )

        scorecards = self.load_scorecards()
        scorecards[target_key] = updated
        ordered = [scorecards[k].to_dict() for k in sorted(scorecards.keys())]
        _locked_rewrite_jsonl(self.scorecards_path, ordered)
        self._trigger_auto_evolve_fail_open()
        return updated

    def ingest_attributed_outcome_event(
        self,
        event: RoleOutcomeEventV1,
        *,
        baseline_pass_rate: float = 0.5,
        baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    ) -> RoleScorecardV1:
        return self.ingest_outcome_event(
            event,
            baseline_pass_rate=baseline_pass_rate,
            baseline_cost_usd=baseline_cost_usd,
            strict_attribution=True,
        )

    def build_contextual_bandit(
        self,
        *,
        routing_ledger_path: str | Path | None = None,
        decay_gamma: float = 0.96,
        release_decay: float = 0.85,
        algorithm: str = "thompson",
        seed: int | None = 42,
        config: Mapping[str, Any] | None = None,
        is_child: bool = True,
    ) -> ContextualSpecializationBandit:
        """Build a ContextualSpecializationBandit warmed from stored outcomes and optional ledger."""
        bandit = ContextualSpecializationBandit(
            decay_gamma=decay_gamma,
            release_decay=release_decay,
            algorithm=algorithm,
            seed=seed,
            config=config,
            is_child=is_child,
        )
        bandit.ingest_role_outcomes_jsonl(self.outcomes_path)
        if routing_ledger_path is not None:
            bandit.ingest_routing_ledger_jsonl(routing_ledger_path)
        return bandit
