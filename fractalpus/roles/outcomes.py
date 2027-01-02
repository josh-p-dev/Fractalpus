"""Closed-loop role outcome attribution, bandit posteriors, and capability ledger receipts.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
Writes append-only outcome records to ``<repo>/.ops/roles/outcomes.jsonl``,
persisted Beta/Thompson bandit posteriors to ``<repo>/.ops/roles/bandit_state.json``,
and measured delta receipts to ``<repo>/.ops/capability_ledger.jsonl`` under
cross-process file locks via ``fractalpus.fs_atomic`` and ``fractalpus.storage_io``.
"""

from __future__ import annotations

import json
import math
import pathlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.storage_io import (
    file_lock,
    locked_append_jsonl,
    locked_read_jsonl,
    spool_files_for,
)

OUTCOMES_REL_PATH = pathlib.Path(".ops") / "roles" / "outcomes.jsonl"
BANDIT_STATE_REL_PATH = pathlib.Path(".ops") / "roles" / "bandit_state.json"
CAPABILITY_LEDGER_REL_PATH = pathlib.Path(".ops") / "capability_ledger.jsonl"
SPECIALIZATION_OUTCOMES_REL_PATH = pathlib.Path(".ops") / "specialization" / "role_outcomes.jsonl"
AUTO_EVOLVE_STATE_REL_PATH = pathlib.Path(".ops") / "specialization" / ".auto_evolve_state.json"

DEFAULT_PRIOR_ALPHA = 1.0
DEFAULT_PRIOR_BETA = 1.0
_OUTCOME_APPEND_LOCK_BUDGET_S = 0.05


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _resolve_repo_root(repo_root: pathlib.Path | str) -> pathlib.Path:
    root = pathlib.Path(repo_root).resolve()
    if root.name == ".ops":
        return root.parent
    return root


def _outcomes_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / OUTCOMES_REL_PATH


def _bandit_state_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / BANDIT_STATE_REL_PATH


def _capability_ledger_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / CAPABILITY_LEDGER_REL_PATH


def _specialization_outcomes_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / SPECIALIZATION_OUTCOMES_REL_PATH


def _auto_evolve_state_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / AUTO_EVOLVE_STATE_REL_PATH


def _count_jsonl_lines(path: pathlib.Path) -> int:
    total = 0
    if path.is_file():
        with path.open("r", encoding="utf-8-sig") as fh:
            total += sum(1 for line in fh if line.strip())
    for spool_path in spool_files_for(path):
        try:
            with spool_path.open("r", encoding="utf-8-sig") as fh:
                total += sum(1 for line in fh if line.strip())
        except OSError:
            continue
    return total


_NON_VERIFIED_FIVE_STATES = frozenset(
    {"UNVERIFIED_RETIREMENT_ONLY", "CONTESTED_OR_INCONCLUSIVE"}
)


def _is_outcome_verified(outcome: RoleOutcomeV1) -> bool:
    """Return False when metadata explicitly flags the outcome as unverified/non-decisive."""
    meta = outcome.metadata if isinstance(outcome.metadata, Mapping) else {}
    if "outcome_verified" in meta and meta.get("outcome_verified") is not None:
        return meta.get("outcome_verified") is True
    five_state = str(meta.get("five_state") or "").strip().upper()
    return five_state not in _NON_VERIFIED_FIVE_STATES


def auto_evolve_trigger(
    repo_root: pathlib.Path | str,
    *,
    outcome: RoleOutcomeV1 | None = None,
    min_new_events: int = 1,
    run_live_evolution: bool = True,
    mirror_outcome: bool = True,
) -> dict[str, Any]:
    """Mirror role outcomes to ``.ops/specialization/role_outcomes.jsonl`` and advance ``.auto_evolve_state.json``.

    Guarantees atomic writes, monotonic ``outcomes_count`` progression, and zero
    silent swallowing of filesystem or JSON errors.
    """
    root = _resolve_repo_root(repo_root)
    spec_outcomes_path = _specialization_outcomes_path(root)
    state_path = _auto_evolve_state_path(root)
    roles_outcomes_path = _outcomes_path(root)
    spec_outcomes_path.parent.mkdir(parents=True, exist_ok=True)

    now_iso = _utc_now_iso()
    if outcome is not None and mirror_outcome:
        locked_append_jsonl(
            spec_outcomes_path,
            outcome.to_dict(),
            lock_budget_s=_OUTCOME_APPEND_LOCK_BUDGET_S,
            spool_on_timeout=True,
        )

    with file_lock(state_path):
        prev_state: dict[str, Any] = {}
        if state_path.is_file():
            try:
                parsed = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(parsed, Mapping):
                    prev_state = dict(parsed)
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Malformed auto-evolve state at {state_path}: {exc}") from exc

        prev_outcomes = max(0, _safe_int(prev_state.get("outcomes_count")))
        prev_receipts = max(0, _safe_int(prev_state.get("receipts_count")))
        spec_lines = _count_jsonl_lines(spec_outcomes_path)
        roles_lines = _count_jsonl_lines(roles_outcomes_path)
        new_outcomes_count = max(spec_lines, roles_lines, prev_outcomes + (1 if outcome is not None else 0))
        receipts_path = spec_outcomes_path.parent / "receipts.jsonl"
        receipts_count = max(prev_receipts, _count_jsonl_lines(receipts_path))

        new_state: dict[str, Any] = {
            **prev_state,
            "outcomes_count": new_outcomes_count,
            "receipts_count": receipts_count,
            "last_evolved_utc": str(prev_state.get("last_evolved_utc") or now_iso),
            "last_role_outcome_utc": (
                str(outcome.recorded_utc or now_iso)
                if outcome is not None
                else str(prev_state.get("last_role_outcome_utc") or now_iso)
            ),
            "last_role_id": (
                str(outcome.role_id)
                if outcome is not None
                else str(prev_state.get("last_role_id") or "")
            ),
        }
        atomic_write_json(state_path, new_state)

    evolve_result: dict[str, Any] | None = None
    delta_events = max(0, new_outcomes_count - prev_outcomes)
    if run_live_evolution and delta_events >= max(1, int(min_new_events)):
        from fractalpus.specialization.auto_evolver import maybe_auto_evolve_store
        from fractalpus.specialization.store import SpecializationStore

        store = SpecializationStore(
            spec_outcomes_path.parent,
            resolve_worktree=False,
            auto_evolve=False,
            repo_root=root,
        )
        evolve_result = maybe_auto_evolve_store(store, min_new_events=min_new_events)
        if evolve_result is not None:
            with file_lock(state_path):
                after_state: dict[str, Any] = {}
                if state_path.is_file():
                    raw_after = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(raw_after, Mapping):
                        after_state = dict(raw_after)
                merged_count = max(
                    new_outcomes_count,
                    _safe_int(after_state.get("outcomes_count")),
                )
                after_state["outcomes_count"] = merged_count
                after_state["last_evolved_utc"] = str(after_state.get("last_evolved_utc") or now_iso)
                after_state["last_role_outcome_utc"] = new_state["last_role_outcome_utc"]
                after_state["last_role_id"] = new_state["last_role_id"]
                atomic_write_json(state_path, after_state)
                new_state = after_state

    return {
        "triggered": True,
        "evolved": evolve_result is not None,
        "outcomes_count": _safe_int(new_state.get("outcomes_count")),
        "previous_outcomes_count": prev_outcomes,
        "role_outcomes_path": str(spec_outcomes_path),
        "auto_evolve_state_path": str(state_path),
        "evolve_result": evolve_result,
    }


@dataclass(frozen=True)
class RoleOutcomeV1:
    """Immutable outcome record for a single role invocation or verified shift retire."""

    role_id: str
    version: str = "1"
    overlay_id: str = ""
    shift_id: str = ""
    cid: str = ""
    verified_pass: bool = False
    first_pass_ci: bool = False
    scar_count: int = 0
    tokens_used: int = 0
    tokens_saved: int = 0
    effective: bool = False
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "RoleOutcomeV1",
            "role_id": str(self.role_id),
            "version": str(self.version),
            "overlay_id": str(self.overlay_id),
            "shift_id": str(self.shift_id),
            "cid": str(self.cid),
            "verified_pass": bool(self.verified_pass),
            "first_pass_ci": bool(self.first_pass_ci),
            "scar_count": max(0, _safe_int(self.scar_count)),
            "tokens_used": max(0, _safe_int(self.tokens_used)),
            "tokens_saved": _safe_int(self.tokens_saved),
            "effective": bool(self.effective),
            "recorded_utc": str(self.recorded_utc or _utc_now_iso()),
            "metadata": dict(self.metadata) if isinstance(self.metadata, Mapping) else {},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleOutcomeV1:
        meta = data.get("metadata")
        return cls(
            role_id=str(data.get("role_id") or "").strip(),
            version=str(data.get("version") or "1").strip(),
            overlay_id=str(data.get("overlay_id") or "").strip(),
            shift_id=str(data.get("shift_id") or "").strip(),
            cid=str(data.get("cid") or "").strip(),
            verified_pass=bool(data.get("verified_pass", False)),
            first_pass_ci=bool(data.get("first_pass_ci", False)),
            scar_count=max(0, _safe_int(data.get("scar_count"))),
            tokens_used=max(0, _safe_int(data.get("tokens_used"))),
            tokens_saved=_safe_int(data.get("tokens_saved")),
            effective=bool(data.get("effective", False)),
            recorded_utc=str(data.get("recorded_utc") or ""),
            metadata=dict(meta) if isinstance(meta, Mapping) else {},
        )


def _update_bandit_entry(
    entry: Mapping[str, Any] | None,
    outcome: RoleOutcomeV1,
) -> dict[str, Any]:
    prev = dict(entry) if isinstance(entry, Mapping) else {}
    invocations = max(0, _safe_int(prev.get("invocations"))) + 1
    effective_count = max(0, _safe_int(prev.get("effective_count"))) + (1 if outcome.effective else 0)

    prev_alpha = _safe_float(prev.get("alpha"), DEFAULT_PRIOR_ALPHA)
    prev_beta = _safe_float(prev.get("beta"), DEFAULT_PRIOR_BETA)
    if prev_alpha <= 0.0:
        prev_alpha = DEFAULT_PRIOR_ALPHA
    if prev_beta <= 0.0:
        prev_beta = DEFAULT_PRIOR_BETA

    # Update Beta posterior on decisive verified pass / failure.
    if outcome.verified_pass and outcome.effective:
        alpha = prev_alpha + 1.0
        beta = prev_beta
    elif outcome.verified_pass:
        alpha = prev_alpha + 0.5
        beta = prev_beta + 0.5
    else:
        alpha = prev_alpha
        beta = prev_beta + 1.0

    prev_scar_total = max(0, _safe_int(prev.get("scar_total")))
    scar_total = prev_scar_total + (1 if outcome.scar_count > 0 else 0)
    scar_rate = scar_total / invocations

    prev_ci_passes = max(0, _safe_int(prev.get("first_pass_ci_count")))
    ci_passes = prev_ci_passes + (1 if outcome.first_pass_ci else 0)
    first_pass_ci_rate = ci_passes / invocations

    tokens_used_total = max(0, _safe_int(prev.get("tokens_used_total"))) + max(0, outcome.tokens_used)
    tokens_saved_total = _safe_int(prev.get("tokens_saved_total")) + outcome.tokens_saved

    return {
        "role_id": outcome.role_id,
        "version": outcome.version,
        "alpha": round(alpha, 6),
        "beta": round(beta, 6),
        "posterior_mean": round(alpha / (alpha + beta), 6),
        "invocations": invocations,
        "effective_count": effective_count,
        "scar_total": scar_total,
        "scar_rate": round(scar_rate, 6),
        "first_pass_ci_count": ci_passes,
        "first_pass_ci_rate": round(first_pass_ci_rate, 6),
        "tokens_used_total": tokens_used_total,
        "tokens_saved_total": tokens_saved_total,
        "last_used_utc": outcome.recorded_utc or _utc_now_iso(),
    }


def load_bandit_state(repo_root: pathlib.Path | str) -> dict[str, dict[str, Any]]:
    """Load persisted per-role bandit posteriors from ``<repo>/.ops/roles/bandit_state.json``."""
    path = _bandit_state_path(repo_root)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    roles_map = raw.get("roles") if isinstance(raw.get("roles"), Mapping) else raw
    out: dict[str, dict[str, Any]] = {}
    for key, val in roles_map.items():
        if isinstance(key, str) and isinstance(val, Mapping):
            out[key] = dict(val)
    return out


def load_role_outcomes(
    repo_root: pathlib.Path | str,
    *,
    role_id: str | None = None,
) -> list[RoleOutcomeV1]:
    """Load append-only ``RoleOutcomeV1`` records from ``<repo>/.ops/roles/outcomes.jsonl``."""
    path = _outcomes_path(repo_root)
    if not path.is_file() and not spool_files_for(path):
        return []
    rows = locked_read_jsonl(path)
    results: list[RoleOutcomeV1] = []
    target_role = str(role_id).strip() if role_id else ""
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        rec = RoleOutcomeV1.from_dict(row)
        if not rec.role_id:
            continue
        if target_role and rec.role_id != target_role:
            continue
        results.append(rec)
    return results


def iter_role_outcome_summaries(
    repo_root: pathlib.Path | str,
    *,
    role_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield aggregated per-role outcome summaries from ``<repo>/.ops/roles/outcomes.jsonl``.

    Missing or empty ledgers yield zero items. Results are yielded in sorted
    ``role_id`` order so downstream auditors remain deterministic across platforms.
    """
    resolved_root = _resolve_repo_root(repo_root)
    outcomes = load_role_outcomes(resolved_root, role_id=role_id)
    if not outcomes:
        return

    buckets: dict[str, dict[str, Any]] = {}
    for rec in outcomes:
        entry = buckets.get(rec.role_id)
        if entry is None:
            entry = {
                "role_id": rec.role_id,
                "repo_root": str(resolved_root),
                "invoked": 0,
                "effective": 0,
                "verified_pass": 0,
                "first_pass_ci": 0,
                "scar_count": 0,
                "tokens_used": 0,
                "tokens_saved": 0,
                "last_recorded_utc": "",
            }
            buckets[rec.role_id] = entry

        entry["invoked"] += 1
        if rec.effective:
            entry["effective"] += 1
        if rec.verified_pass:
            entry["verified_pass"] += 1
        if rec.first_pass_ci:
            entry["first_pass_ci"] += 1
        entry["scar_count"] += max(0, rec.scar_count)
        entry["tokens_used"] += max(0, rec.tokens_used)
        entry["tokens_saved"] += rec.tokens_saved
        if rec.recorded_utc and rec.recorded_utc >= entry["last_recorded_utc"]:
            entry["last_recorded_utc"] = rec.recorded_utc

    for key in sorted(buckets):
        yield buckets[key]


def run_org_learning_audit(
    repo_root: pathlib.Path | str,
    downstream_repos: tuple[pathlib.Path | str, ...] | list[pathlib.Path | str] = (),
    *,
    zombie_min_invocations: int = 5,
    receipt_path: pathlib.Path | str | None = None,
    write_receipt: bool = True,
) -> dict[str, Any]:
    """Run the cross-repo organizational learning uplift auditor from outcomes."""
    from fractalpus.memory.org_learning_auditor import audit_org_learning

    return audit_org_learning(
        repo_root,
        downstream_repos,
        zombie_min_invocations=zombie_min_invocations,
        receipt_path=receipt_path,
        write_receipt=write_receipt,
    )


def _emit_capability_ledger_receipt(
    repo_root: pathlib.Path,
    outcome: RoleOutcomeV1,
    bandit_entry: Mapping[str, Any],
    *,
    outcome_verified: bool = True,
) -> pathlib.Path:
    ledger_path = _capability_ledger_path(repo_root)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "event_type": "role_outcome",
        "capability_id": f"role:{outcome.role_id}",
        "capability_kind": "role",
        "role_id": outcome.role_id,
        "version": outcome.version,
        "overlay_id": outcome.overlay_id,
        "shift_id": outcome.shift_id,
        "cid": outcome.cid,
        "invoked": True,
        "outcome_verified": bool(outcome_verified),
        "effective": bool(outcome.effective),
        "verified_pass": bool(outcome.verified_pass),
        "first_pass_ci": bool(outcome.first_pass_ci),
        "scar_count": max(0, outcome.scar_count),
        "tokens_used": max(0, outcome.tokens_used),
        "tokens_saved": outcome.tokens_saved,
        "net_token_delta": max(0, outcome.tokens_used) - outcome.tokens_saved,
        "posterior_mean": bandit_entry.get("posterior_mean", 0.5),
        "recorded_utc": outcome.recorded_utc or _utc_now_iso(),
    }
    locked_append_jsonl(
        ledger_path,
        receipt,
        lock_budget_s=_OUTCOME_APPEND_LOCK_BUDGET_S,
        spool_on_timeout=True,
    )
    return ledger_path


def record_role_outcome(
    repo_root: pathlib.Path | str,
    outcome: RoleOutcomeV1,
    *,
    emit_capability_ledger: bool = True,
    trigger_auto_evolve: bool = True,
) -> dict[str, Any]:
    """Atomically record a ``RoleOutcomeV1``, update bandit posteriors, and emit a ledger receipt.

    Always appends to both ``<repo>/.ops/roles/outcomes.jsonl`` and
    ``<repo>/.ops/specialization/role_outcomes.jsonl`` under cross-process file locks.
    Bandit posterior updates and live auto-evolution promotion credits ONLY run when
    the outcome is genuinely verified (never for ``UNVERIFIED_RETIREMENT_ONLY`` rows).
    """
    root = _resolve_repo_root(repo_root)
    role_id = str(outcome.role_id or "").strip()
    if not role_id:
        raise ValueError("RoleOutcomeV1.role_id must be a non-empty string")

    outcome_verified = _is_outcome_verified(outcome)
    meta = dict(outcome.metadata) if isinstance(outcome.metadata, Mapping) else {}
    if not outcome_verified:
        meta["outcome_verified"] = False

    recorded_utc = str(outcome.recorded_utc or _utc_now_iso())
    normalized = RoleOutcomeV1(
        role_id=role_id,
        version=str(outcome.version or "1").strip(),
        overlay_id=str(outcome.overlay_id or "").strip(),
        shift_id=str(outcome.shift_id or "").strip(),
        cid=str(outcome.cid or "").strip(),
        verified_pass=bool(outcome.verified_pass) if outcome_verified else False,
        first_pass_ci=bool(outcome.first_pass_ci) if outcome_verified else False,
        scar_count=max(0, _safe_int(outcome.scar_count)),
        tokens_used=max(0, _safe_int(outcome.tokens_used)),
        tokens_saved=_safe_int(outcome.tokens_saved),
        effective=bool(outcome.effective) if outcome_verified else False,
        recorded_utc=recorded_utc,
        metadata=meta,
    )
    row_dict = normalized.to_dict()

    outcomes_path = _outcomes_path(root)
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    locked_append_jsonl(
        outcomes_path,
        row_dict,
        lock_budget_s=_OUTCOME_APPEND_LOCK_BUDGET_S,
        spool_on_timeout=True,
    )

    spec_outcomes_path = _specialization_outcomes_path(root)
    spec_outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    locked_append_jsonl(
        spec_outcomes_path,
        row_dict,
        lock_budget_s=_OUTCOME_APPEND_LOCK_BUDGET_S,
        spool_on_timeout=True,
    )

    bandit_path = _bandit_state_path(root)
    bandit_updated = False
    if outcome_verified:
        bandit_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(bandit_path):
            state = load_bandit_state(root)
            updated_entry = _update_bandit_entry(state.get(role_id), normalized)
            state[role_id] = updated_entry
            payload = {
                "schema_version": "RoleBanditStateV1",
                "updated_utc": recorded_utc,
                "roles": state,
            }
            atomic_write_json(bandit_path, payload)
        bandit_updated = True
    else:
        existing_entry = load_bandit_state(root).get(role_id)
        updated_entry = dict(existing_entry) if isinstance(existing_entry, Mapping) else {}

    ledger_path: pathlib.Path | None = None
    if emit_capability_ledger:
        ledger_path = _emit_capability_ledger_receipt(
            root,
            normalized,
            updated_entry,
            outcome_verified=outcome_verified,
        )

    auto_evolve_res: dict[str, Any] | None = None
    if trigger_auto_evolve:
        auto_evolve_res = auto_evolve_trigger(
            root,
            outcome=normalized,
            min_new_events=1,
            run_live_evolution=outcome_verified,
            mirror_outcome=False,
        )

    return {
        "recorded": True,
        "role_id": role_id,
        "version": normalized.version,
        "outcome_verified": outcome_verified,
        "bandit_updated": bandit_updated,
        "outcomes_path": str(outcomes_path),
        "role_outcomes_path": str(spec_outcomes_path),
        "bandit_state_path": str(bandit_path),
        "capability_ledger_path": str(ledger_path) if ledger_path else "",
        "bandit_entry": updated_entry,
        "effective": normalized.effective,
        "auto_evolve": auto_evolve_res,
    }


__all__ = [
    "AUTO_EVOLVE_STATE_REL_PATH",
    "BANDIT_STATE_REL_PATH",
    "CAPABILITY_LEDGER_REL_PATH",
    "OUTCOMES_REL_PATH",
    "SPECIALIZATION_OUTCOMES_REL_PATH",
    "RoleOutcomeV1",
    "auto_evolve_trigger",
    "iter_role_outcome_summaries",
    "load_bandit_state",
    "load_role_outcomes",
    "record_role_outcome",
    "run_org_learning_audit",
]
