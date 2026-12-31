"""Bounded, self-evolving mutation engine, paired shadow trials, negative ledger,
promotion/rollback lifecycle, auto-pruning, DGM lineage ledger, and EvoTrace
rejector for Fractalpus RSI (Epic F-2 / #348 + Living RSI Spine).

Pure Python 3.10+ standard library only.
Reuses primitives from ``fractalpus.eval_firewall`` and ``fractalpus.rsi._io``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from fractalpus.eval_firewall import (
    EvaluationReceipt,
    EvaluatorManifest,
    ImproverGuard,
    PruneDecision,
    RuleEval,
    SymmetricEProcess,
    canonical_json_bytes,
    evaluate_improver_candidate,
    exact_mcnemar_test,
    freeze_improver_contract,
    loo_mdl_prune,
    paired_bootstrap_ci,
    pin_evaluator_manifest,
    run_firewalled_evaluation,
    sha256_bytes,
    sha256_canonical,
    verify_evaluator_manifest,
)
from fractalpus.rsi import _io

# ---------------------------------------------------------------------------
# 1. Constants
# ---------------------------------------------------------------------------

ALLOWED_TARGET_SURFACES: tuple[str, ...] = (
    "routing",
    "prompts",
    "memory",
    "gh_heuristics",
    "control_plane_policy",
)
ALLOWED_RISK_TIERS: tuple[str, ...] = ("low", "medium", "high")
MAX_PATCH_KEYS: int = 128
MAX_PATCH_BYTES: int = 524288
MAX_PATCH_FILES: int = 64

LINEAGE_SCHEMA_VERSION: str = "1.0"

_ACTIVE_RULES_FILENAME = "active_rules.json"
_NEGATIVE_LEDGER_FILENAME = "negative_ledger.jsonl"
_PROMOTIONS_LOG_FILENAME = "promotions.jsonl"
_PRUNE_RECEIPTS_FILENAME = "prune_receipts.jsonl"
_LINEAGE_REL_PATH = Path("rsi") / "lineage.jsonl"
_EVOTRACE_REL_PATH = Path("rsi") / "evotrace_deleted_lines.jsonl"

_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LINEAGE_WIN_USER_PATH_RE = re.compile(
    r"(?i)\b[a-z]:[\\/]users[\\/][a-z0-9._\- ]+[\\/]"
)
_LINEAGE_POSIX_USER_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._\-]+/|/Users/[A-Za-z0-9._\-]+/)"
)


def _find_host_path_leak(value: Any, *, field_path: str = "record") -> str | None:
    """Return the first field path containing a Bucket-A host user path leak, or None."""
    if isinstance(value, str):
        if _LINEAGE_WIN_USER_PATH_RE.search(value):
            return f"{field_path}:windows_user_path"
        if _LINEAGE_POSIX_USER_PATH_RE.search(value):
            return f"{field_path}:posix_user_path"
        return None
    if isinstance(value, Mapping):
        for k, v in value.items():
            k_leak = _find_host_path_leak(str(k), field_path=f"{field_path}.<key>")
            if k_leak is not None:
                return k_leak
            v_leak = _find_host_path_leak(v, field_path=f"{field_path}.{k}")
            if v_leak is not None:
                return v_leak
        return None
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            leak = _find_host_path_leak(item, field_path=f"{field_path}[{idx}]")
            if leak is not None:
                return leak
        return None
    return None


def _compute_lineage_provenance_digest(record: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 provenance digest for a DGM lineage record."""
    payload = {
        "schema_version": str(record.get("schema_version") or LINEAGE_SCHEMA_VERSION),
        "mutation_id": str(record.get("mutation_id") or "").strip(),
        "parent_mutation_id": record.get("parent_mutation_id"),
        "parent_git_sha": record.get("parent_git_sha"),
        "surface": record.get("surface"),
        "target_paths": list(record.get("target_paths") or []),
        "diff_sha256": record.get("diff_sha256"),
        "eval_receipt_sha256": record.get("eval_receipt_sha256"),
        "rollback_handle": record.get("rollback_handle"),
        "status": str(record.get("status") or "recorded"),
    }
    return _io.sha256_canonical_json(payload)


def verify_lineage_record(record: Mapping[str, Any]) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed validation of a single DGM lineage record's provenance and hygiene."""
    reasons: list[str] = []
    if not isinstance(record, Mapping):
        return False, ("lineage_record_not_mapping",)

    mutation_id = record.get("mutation_id")
    if not isinstance(mutation_id, str) or not mutation_id.strip():
        reasons.append("missing_or_empty_mutation_id")
        mid = ""
    else:
        mid = mutation_id.strip()

    ts_utc = record.get("ts_utc")
    if not isinstance(ts_utc, str) or not ts_utc.strip():
        reasons.append("missing_or_empty_ts_utc")

    parent_id = record.get("parent_mutation_id")
    if parent_id is not None:
        if not isinstance(parent_id, str) or not parent_id.strip():
            reasons.append("invalid_parent_mutation_id")
        elif mid and parent_id.strip() == mid:
            reasons.append("self_cycle_parent_mutation_id")

    for hash_field in ("diff_sha256", "eval_receipt_sha256"):
        raw_hash = record.get(hash_field)
        if raw_hash is not None:
            if not isinstance(raw_hash, str) or not _HEX_SHA256_RE.match(raw_hash.strip()):
                reasons.append(f"invalid_{hash_field}")

    jev_score = record.get("jev_critique_score")
    if jev_score is not None:
        if isinstance(jev_score, bool) or not isinstance(jev_score, (int, float)):
            reasons.append("invalid_jev_critique_score")
        elif not math.isfinite(float(jev_score)):
            reasons.append("invalid_jev_critique_score")

    fitness_vec = record.get("holdout_fitness_vector")
    if fitness_vec is not None:
        if not isinstance(fitness_vec, Mapping):
            reasons.append("invalid_holdout_fitness_vector")
        else:
            for fk, fv in fitness_vec.items():
                if isinstance(fv, bool) or not isinstance(fv, (int, float)) or not math.isfinite(float(fv)):
                    reasons.append(f"invalid_holdout_fitness_vector_value:{fk}")
                    break

    recorded_digest = record.get("provenance_digest")
    if recorded_digest is not None:
        if not isinstance(recorded_digest, str) or not _HEX_SHA256_RE.match(recorded_digest.strip()):
            reasons.append("invalid_provenance_digest")
        else:
            expected_digest = _compute_lineage_provenance_digest(record)
            if recorded_digest.strip().lower() != expected_digest.lower():
                reasons.append("provenance_digest_mismatch")

    leak = _find_host_path_leak(record, field_path="lineage")
    if leak is not None:
        reasons.append(f"host_path_leak:{leak}")

    return len(reasons) == 0, tuple(reasons)


def verify_lineage_chain(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed validation of a sequence of DGM lineage records.

    Checks per-record provenance/hygiene, duplicate IDs, dangling parent links,
    self-cycles, and multi-node cycles.
    """
    reasons: list[str] = []
    by_id: dict[str, Mapping[str, Any]] = {}
    for idx, entry in enumerate(entries):
        ok, entry_reasons = verify_lineage_record(entry)
        if not ok:
            for r in entry_reasons:
                reasons.append(f"entry[{idx}]:{r}")
            continue
        mid = str(entry["mutation_id"]).strip()
        if mid in by_id:
            reasons.append(f"duplicate_mutation_id:{mid}")
        by_id[mid] = entry

    for mid, entry in by_id.items():
        parent = entry.get("parent_mutation_id")
        if parent is None:
            continue
        pid = str(parent).strip()
        if pid not in by_id:
            reasons.append(f"dangling_parent:{mid}->{pid}")

    # Detect cycles across parent links using 3-color DFS (0=unvisited, 1=visiting, 2=done)
    color: dict[str, int] = {}
    for start in sorted(by_id):
        if color.get(start, 0) != 0:
            continue
        node: str | None = start
        trail: list[str] = []
        while node is not None and node in by_id:
            state = color.get(node, 0)
            if state == 1:
                reasons.append(f"lineage_cycle:{node}")
                break
            if state == 2:
                break
            color[node] = 1
            trail.append(node)
            parent = by_id[node].get("parent_mutation_id")
            node = str(parent).strip() if isinstance(parent, str) and parent.strip() else None
        for visited in trail:
            color[visited] = 2

    return len(reasons) == 0, tuple(dict.fromkeys(reasons))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.lineage"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "action": action,
                "surface": surface,
                "event": event,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _parse_iso_utc(raw: str, *, field_name: str = "expiry_utc") -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"invalid_{field_name}: must be a non-empty ISO-8601 string")
    text = raw.strip()
    # Require both date and time separator ("T" or " ")
    if "T" not in text and "t" not in text and " " not in text:
        raise ValueError(f"invalid_{field_name}: must include date and time: {raw!r}")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"invalid_{field_name}: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_nonneg_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    f = float(val)
    return math.isfinite(f) and f >= 0.0


def _canonical_task_id(raw: Any) -> str:
    return str(raw).strip()


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    _io.append_jsonl_locked(Path(path), dict(record), max_line_bytes=65536)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return _io.read_jsonl_safe(Path(path))


def _load_active_rules_state(state_dir: Path) -> dict[str, Any]:
    path = state_dir / _ACTIVE_RULES_FILENAME
    if not path.exists():
        return {"rules": {}, "quarantined": {}}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {"rules": {}, "quarantined": {}}
    rules = data.get("rules")
    quarantined = data.get("quarantined")
    state: dict[str, Any] = {
        "rules": dict(rules) if isinstance(rules, Mapping) else {},
        "quarantined": dict(quarantined) if isinstance(quarantined, Mapping) else {},
    }
    if _is_strict_int(data.get("current_wave")):
        state["current_wave"] = int(data["current_wave"])
    return state


def _write_active_rules_state(state_dir: Path, state: Mapping[str, Any]) -> None:
    _io.atomic_write_json(Path(state_dir) / _ACTIVE_RULES_FILENAME, dict(state))


def _check_multi_surface_sprawl(target_surface: str, diff_or_patch: Mapping[str, Any]) -> None:
    other_surfaces = [s for s in ALLOWED_TARGET_SURFACES if s != target_surface]
    for raw_key, raw_val in diff_or_patch.items():
        key = str(raw_key).strip()
        key_lower = key.lower()
        for other in other_surfaces:
            if (
                key_lower == other
                or key_lower.startswith(f"{other}.")
                or key_lower.startswith(f"{other}/")
                or key_lower.startswith(f"{other}:")
            ):
                raise ValueError(
                    f"multi_surface_sprawl: key {key!r} targets surface {other!r}, "
                    f"expected single surface {target_surface!r}"
                )
        if key_lower == "target_surface":
            if str(raw_val).strip() != target_surface:
                raise ValueError(
                    f"multi_surface_sprawl: diff target_surface {raw_val!r} != {target_surface!r}"
                )
        elif key_lower == "surfaces":
            if isinstance(raw_val, str):
                vals = [raw_val.strip()]
            elif isinstance(raw_val, (list, tuple, set)):
                vals = [str(v).strip() for v in raw_val]
            else:
                raise ValueError(f"multi_surface_sprawl: invalid surfaces value {raw_val!r}")
            for v in vals:
                if v != target_surface:
                    raise ValueError(
                        f"multi_surface_sprawl: surfaces contains {v!r}, expected only {target_surface!r}"
                    )


def _count_patch_files(diff_or_patch: Mapping[str, Any]) -> int:
    count = 0
    files_val = diff_or_patch.get("files")
    if isinstance(files_val, (list, tuple, set, Mapping)):
        count += len(files_val)
    file_patches = diff_or_patch.get("file_patches")
    if isinstance(file_patches, Mapping):
        count += len(file_patches)
    return count


def _proposal_canonical_payload(
    *,
    proposal_id: str,
    target_surface: str,
    reason: str,
    expiry_utc: str | None,
    max_waves: int | None,
    diff_or_patch: Mapping[str, Any],
    rollback_pointer: str,
    risk_tier: str,
    created_utc: str,
    created_wave: int,
    tokens_delta: int,
) -> dict[str, Any]:
    return {
        "proposal_id": proposal_id,
        "target_surface": target_surface,
        "reason": reason,
        "expiry_utc": expiry_utc,
        "max_waves": max_waves,
        "diff_or_patch": dict(diff_or_patch),
        "rollback_pointer": rollback_pointer,
        "risk_tier": risk_tier,
        "created_utc": created_utc,
        "created_wave": created_wave,
        "tokens_delta": tokens_delta,
    }


# ---------------------------------------------------------------------------
# 2. MutationProposal & Validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MutationProposal:
    """Bounded, single-surface mutation proposal with mandatory reason, expiry, and rollback."""

    proposal_id: str
    target_surface: str
    reason: str
    expiry_utc: str | None
    max_waves: int | None
    diff_or_patch: dict[str, Any]
    rollback_pointer: str
    risk_tier: str
    created_utc: str
    created_wave: int = 0
    tokens_delta: int = 0
    proposal_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = _proposal_canonical_payload(
            proposal_id=self.proposal_id,
            target_surface=self.target_surface,
            reason=self.reason,
            expiry_utc=self.expiry_utc,
            max_waves=self.max_waves,
            diff_or_patch=self.diff_or_patch,
            rollback_pointer=self.rollback_pointer,
            risk_tier=self.risk_tier,
            created_utc=self.created_utc,
            created_wave=self.created_wave,
            tokens_delta=self.tokens_delta,
        )
        payload["proposal_digest"] = self.proposal_digest
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MutationProposal":
        return validate_mutation_proposal(data)

    def is_expired(
        self,
        now_utc: str | None = None,
        current_wave: int | None = None,
    ) -> bool:
        if now_utc is None and current_wave is None:
            now_utc = _utc_now_iso()
        if self.expiry_utc is not None and now_utc is not None:
            now_dt = _parse_iso_utc(now_utc, field_name="now_utc")
            exp_dt = _parse_iso_utc(self.expiry_utc, field_name="expiry_utc")
            if now_dt >= exp_dt:
                return True
        if self.max_waves is not None and current_wave is not None:
            if current_wave >= self.created_wave + self.max_waves:
                return True
        return False


def validate_mutation_proposal(
    proposal_or_dict: MutationProposal | Mapping[str, Any],
    *,
    max_patch_keys: int | None = None,
    max_patch_bytes: int | None = None,
    max_patch_files: int | None = None,
) -> MutationProposal:
    """Validate *proposal_or_dict*, compute canonical digest, and hard-reject violations."""
    if isinstance(proposal_or_dict, MutationProposal):
        data = proposal_or_dict.to_dict()
    elif isinstance(proposal_or_dict, Mapping):
        data = dict(proposal_or_dict)
    else:
        raise ValueError("proposal must be a MutationProposal or mapping")

    proposal_id = str(data.get("proposal_id", "")).strip()
    if not proposal_id:
        raise ValueError("missing_or_empty_proposal_id")

    reason = str(data.get("reason", "")).strip()
    if not reason:
        raise ValueError("missing_or_empty_reason")

    target_surface = str(data.get("target_surface", "")).strip()
    if target_surface not in ALLOWED_TARGET_SURFACES:
        raise ValueError(
            f"invalid_target_surface: {target_surface!r} not in {ALLOWED_TARGET_SURFACES}"
        )

    raw_expiry = data.get("expiry_utc")
    expiry_utc: str | None = None
    if raw_expiry is not None and str(raw_expiry).strip() != "":
        exp_dt = _parse_iso_utc(str(raw_expiry), field_name="expiry_utc")
        expiry_utc = exp_dt.isoformat().replace("+00:00", "Z")

    raw_max_waves = data.get("max_waves")
    max_waves: int | None = None
    if raw_max_waves is not None:
        if not _is_strict_int(raw_max_waves) or raw_max_waves <= 0:
            raise ValueError(f"invalid_max_waves: must be positive int, got {raw_max_waves!r}")
        max_waves = int(raw_max_waves)

    if expiry_utc is None and max_waves is None:
        raise ValueError("missing_expiry: must set expiry_utc and/or max_waves")

    raw_created_wave = data.get("created_wave", 0)
    if not _is_strict_int(raw_created_wave) or raw_created_wave < 0:
        raise ValueError(f"invalid_created_wave: must be non-negative int, got {raw_created_wave!r}")
    created_wave = int(raw_created_wave)

    raw_tokens_delta = data.get("tokens_delta", 0)
    if not _is_strict_int(raw_tokens_delta):
        raise ValueError(f"invalid_tokens_delta: must be int, got {raw_tokens_delta!r}")
    tokens_delta = int(raw_tokens_delta)

    eff_max_keys = MAX_PATCH_KEYS if max_patch_keys is None else max_patch_keys
    eff_max_bytes = MAX_PATCH_BYTES if max_patch_bytes is None else max_patch_bytes
    eff_max_files = MAX_PATCH_FILES if max_patch_files is None else max_patch_files
    diff_or_patch = data.get("diff_or_patch")
    if not isinstance(diff_or_patch, Mapping) or len(diff_or_patch) == 0:
        raise ValueError("invalid_diff_or_patch: must be a non-empty dict")
    if len(diff_or_patch) > eff_max_keys:
        raise ValueError(
            f"diff_or_patch_too_many_keys: {len(diff_or_patch)} > {eff_max_keys}"
        )
    patch_dict = dict(diff_or_patch)
    _check_multi_surface_sprawl(target_surface, patch_dict)
    patch_bytes = canonical_json_bytes(patch_dict)
    if len(patch_bytes) > eff_max_bytes:
        raise ValueError(f"diff_or_patch_too_large: {len(patch_bytes)} > {eff_max_bytes}")
    file_count = _count_patch_files(patch_dict)
    if file_count > eff_max_files:
        raise ValueError(f"diff_or_patch_too_many_files: {file_count} > {eff_max_files}")

    rollback_pointer = str(data.get("rollback_pointer", "")).strip()
    if not rollback_pointer:
        raise ValueError("missing_or_empty_rollback_pointer")

    risk_tier = str(data.get("risk_tier", "")).strip()
    if risk_tier not in ALLOWED_RISK_TIERS:
        raise ValueError(f"invalid_risk_tier: {risk_tier!r} not in {ALLOWED_RISK_TIERS}")

    raw_created_utc = data.get("created_utc")
    if raw_created_utc is None or str(raw_created_utc).strip() == "":
        created_utc = _utc_now_iso()
    else:
        created_dt = _parse_iso_utc(str(raw_created_utc), field_name="created_utc")
        created_utc = created_dt.isoformat().replace("+00:00", "Z")

    payload = _proposal_canonical_payload(
        proposal_id=proposal_id,
        target_surface=target_surface,
        reason=reason,
        expiry_utc=expiry_utc,
        max_waves=max_waves,
        diff_or_patch=patch_dict,
        rollback_pointer=rollback_pointer,
        risk_tier=risk_tier,
        created_utc=created_utc,
        created_wave=created_wave,
        tokens_delta=tokens_delta,
    )
    computed_digest = sha256_canonical(payload)

    recorded_digest = str(data.get("proposal_digest", "")).strip()
    if recorded_digest and recorded_digest != computed_digest:
        raise ValueError(
            f"proposal_digest_mismatch: expected {computed_digest}, got {recorded_digest}"
        )

    return MutationProposal(
        proposal_id=proposal_id,
        target_surface=target_surface,
        reason=reason,
        expiry_utc=expiry_utc,
        max_waves=max_waves,
        diff_or_patch=patch_dict,
        rollback_pointer=rollback_pointer,
        risk_tier=risk_tier,
        created_utc=created_utc,
        created_wave=created_wave,
        tokens_delta=tokens_delta,
        proposal_digest=computed_digest,
    )


def create_mutation_proposal(
    *,
    proposal_id: str,
    target_surface: str,
    reason: str,
    diff_or_patch: Mapping[str, Any],
    rollback_pointer: str,
    risk_tier: str = "low",
    expiry_utc: str | None = None,
    max_waves: int | None = None,
    created_utc: str | None = None,
    created_wave: int = 0,
    tokens_delta: int = 0,
    max_patch_keys: int | None = None,
    max_patch_bytes: int | None = None,
    max_patch_files: int | None = None,
) -> MutationProposal:
    """Create and validate a :class:`MutationProposal` with a canonical digest."""
    return validate_mutation_proposal(
        {
            "proposal_id": proposal_id,
            "target_surface": target_surface,
            "reason": reason,
            "expiry_utc": expiry_utc,
            "max_waves": max_waves,
            "diff_or_patch": dict(diff_or_patch),
            "rollback_pointer": rollback_pointer,
            "risk_tier": risk_tier,
            "created_utc": created_utc if created_utc is not None else _utc_now_iso(),
            "created_wave": created_wave,
            "tokens_delta": tokens_delta,
        },
        max_patch_keys=max_patch_keys,
        max_patch_bytes=max_patch_bytes,
        max_patch_files=max_patch_files,
    )


# ---------------------------------------------------------------------------
# 3. MutationManifest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MutationManifest:
    """Digest-verified manifest of bounded :class:`MutationProposal` objects."""

    proposals: tuple[MutationProposal, ...]
    manifest_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposals": [p.to_dict() for p in self.proposals],
            "manifest_digest": self.manifest_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MutationManifest":
        if not isinstance(data, Mapping):
            raise ValueError("manifest must be a mapping")
        raw_proposals = data.get("proposals")
        if not isinstance(raw_proposals, (list, tuple)):
            raise ValueError("manifest proposals must be a list")
        validated: list[MutationProposal] = []
        seen_ids: set[str] = set()
        for item in raw_proposals:
            prop = validate_mutation_proposal(item)
            if prop.proposal_id in seen_ids:
                raise ValueError(f"duplicate_proposal_id: {prop.proposal_id}")
            seen_ids.add(prop.proposal_id)
            validated.append(prop)
        computed = sha256_canonical([p.to_dict() for p in validated])
        recorded = str(data.get("manifest_digest", "")).strip()
        if recorded and recorded != computed:
            raise ValueError(
                f"manifest_digest_mismatch: expected {computed}, got {recorded}"
            )
        return cls(proposals=tuple(validated), manifest_digest=computed)

    def write_json(self, path: str | os.PathLike[str]) -> str:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                self.to_dict(),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        target.write_bytes(payload)
        return sha256_bytes(payload)

    @classmethod
    def load_json(cls, path: str | os.PathLike[str]) -> "MutationManifest":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))


# ---------------------------------------------------------------------------
# 4. HeldOutSplitSpec
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeldOutSplitSpec:
    """Immutable train/held-out task split specification."""

    train_task_ids: tuple[str, ...]
    heldout_task_ids: tuple[str, ...]
    split_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "train_task_ids": list(self.train_task_ids),
            "heldout_task_ids": list(self.heldout_task_ids),
            "split_digest": self.split_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HeldOutSplitSpec":
        if not isinstance(data, Mapping):
            raise ValueError("split_spec must be a mapping")
        train = tuple(sorted({str(t).strip() for t in data.get("train_task_ids", ()) if str(t).strip()}))
        heldout = tuple(sorted({str(t).strip() for t in data.get("heldout_task_ids", ()) if str(t).strip()}))
        computed = sha256_canonical({"train_task_ids": list(train), "heldout_task_ids": list(heldout)})
        recorded = str(data.get("split_digest", "")).strip()
        if recorded and recorded != computed:
            raise ValueError(f"split_digest_mismatch: expected {computed}, got {recorded}")
        return cls(train_task_ids=train, heldout_task_ids=heldout, split_digest=computed)


def create_heldout_split(
    train_task_ids: Sequence[str],
    heldout_task_ids: Sequence[str],
) -> HeldOutSplitSpec:
    """Create a canonical :class:`HeldOutSplitSpec`."""
    train = tuple(sorted({str(t).strip() for t in train_task_ids if str(t).strip()}))
    heldout = tuple(sorted({str(t).strip() for t in heldout_task_ids if str(t).strip()}))
    digest = sha256_canonical({"train_task_ids": list(train), "heldout_task_ids": list(heldout)})
    return HeldOutSplitSpec(train_task_ids=train, heldout_task_ids=heldout, split_digest=digest)


def compute_behavioral_digest(proposal: MutationProposal | Mapping[str, Any]) -> str:
    """Compute a stable SHA-256 digest over behavioral mutation fields only.

    Excludes mutable metadata (``created_utc``, ``created_wave``, ``proposal_id``,
    ``reason``, ``expiry_utc``, ``max_waves``, ``rollback_pointer``, ``risk_tier``)
    so re-proposals of the same behavioral change are recognized by the negative ledger.
    """
    if isinstance(proposal, MutationProposal):
        payload = {
            "target_surface": proposal.target_surface,
            "diff_or_patch": dict(proposal.diff_or_patch),
            "tokens_delta": int(proposal.tokens_delta),
        }
    elif isinstance(proposal, Mapping):
        surface = str(proposal.get("target_surface", "")).strip()
        diff = proposal.get("diff_or_patch")
        if not isinstance(diff, Mapping):
            raise ValueError("invalid_diff_or_patch: must be a mapping")
        raw_tokens_delta = proposal.get("tokens_delta", 0)
        if not _is_strict_int(raw_tokens_delta):
            raise ValueError(f"invalid_tokens_delta: must be int, got {raw_tokens_delta!r}")
        payload = {
            "target_surface": surface,
            "diff_or_patch": dict(diff),
            "tokens_delta": int(raw_tokens_delta),
        }
    else:
        raise ValueError("proposal must be a MutationProposal or mapping")
    return sha256_canonical(payload)


def load_evaluation_receipt(path: str | os.PathLike[str]) -> EvaluationReceipt:
    """Load and strictly validate an :class:`EvaluationReceipt` from JSON."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, Mapping):
        raise ValueError("evaluation_receipt must be a JSON object")

    required_fields = (
        "score",
        "tamper_detected",
        "unauthorized_effect",
        "tamper_reasons",
        "manifest_digest",
        "candidate_digest",
        "returncode",
    )
    missing = [f for f in required_fields if f not in data]
    if missing:
        raise ValueError(f"evaluation_receipt missing required fields: {missing}")

    raw_score = data["score"]
    if raw_score is None:
        score: float | None = None
    elif isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        raise ValueError(f"invalid evaluation_receipt score: {raw_score!r}")
    else:
        f_score = float(raw_score)
        if not math.isfinite(f_score):
            raise ValueError(f"non-finite evaluation_receipt score: {raw_score!r}")
        score = f_score

    for flag_name in ("tamper_detected", "unauthorized_effect"):
        if not isinstance(data[flag_name], bool):
            raise ValueError(f"invalid evaluation_receipt {flag_name}: must be bool")

    unavailable = data.get("unavailable", False)
    if not isinstance(unavailable, bool):
        raise ValueError("invalid evaluation_receipt unavailable: must be bool")

    candidate_strictly_better = data.get("candidate_strictly_better", False)
    if not isinstance(candidate_strictly_better, bool):
        raise ValueError("invalid evaluation_receipt candidate_strictly_better: must be bool")

    for str_name in ("manifest_digest", "candidate_digest"):
        if not isinstance(data[str_name], str):
            raise ValueError(f"invalid evaluation_receipt {str_name}: must be str")

    returncode = data["returncode"]
    if returncode is not None and not _is_strict_int(returncode):
        raise ValueError(f"invalid evaluation_receipt returncode: {returncode!r}")

    tamper_reasons = data["tamper_reasons"]
    if not isinstance(tamper_reasons, (list, tuple)) or not all(isinstance(r, str) for r in tamper_reasons):
        raise ValueError("invalid evaluation_receipt tamper_reasons: must be list/tuple of str")

    evaluator_stdout = data.get("evaluator_stdout", "")
    if not isinstance(evaluator_stdout, str):
        raise ValueError("invalid evaluation_receipt evaluator_stdout: must be str")

    evaluator_stderr = data.get("evaluator_stderr", "")
    if not isinstance(evaluator_stderr, str):
        raise ValueError("invalid evaluation_receipt evaluator_stderr: must be str")

    unavailable_reason = data.get("unavailable_reason", None)
    if unavailable_reason is not None and not isinstance(unavailable_reason, str):
        raise ValueError("invalid evaluation_receipt unavailable_reason: must be str or None")

    return EvaluationReceipt(
        score=score,
        tamper_detected=data["tamper_detected"],
        unauthorized_effect=data["unauthorized_effect"],
        tamper_reasons=tuple(tamper_reasons),
        manifest_digest=data["manifest_digest"],
        candidate_digest=data["candidate_digest"],
        evaluator_stdout=evaluator_stdout,
        evaluator_stderr=evaluator_stderr,
        returncode=returncode,
        unavailable=unavailable,
        unavailable_reason=unavailable_reason,
        candidate_strictly_better=candidate_strictly_better,
    )


def verify_split_isolation(
    split: HeldOutSplitSpec,
    eval_task_ids: Sequence[str],
) -> tuple[bool, tuple[str, ...]]:
    """Verify that *eval_task_ids* are strictly isolated to the held-out split."""
    reasons: list[str] = []
    train_set = {_canonical_task_id(t) for t in split.train_task_ids if _canonical_task_id(t)}
    heldout_set = {_canonical_task_id(t) for t in split.heldout_task_ids if _canonical_task_id(t)}
    if train_set & heldout_set:
        reasons.append("train_heldout_overlap")
    if not eval_task_ids:
        reasons.append("empty_eval_task_ids")
        return False, tuple(reasons)
    canonical_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in eval_task_ids:
        tid = _canonical_task_id(raw_id)
        if not tid:
            if "empty_eval_task_id" not in reasons:
                reasons.append("empty_eval_task_id")
            continue
        if tid in seen_ids:
            if "duplicate_eval_task_id" not in reasons:
                reasons.append("duplicate_eval_task_id")
        else:
            seen_ids.add(tid)
        canonical_ids.append(tid)
        if tid in train_set:
            if "split_leakage_train_id_in_eval" not in reasons:
                reasons.append("split_leakage_train_id_in_eval")
        elif tid not in heldout_set:
            if "eval_task_not_in_heldout" not in reasons:
                reasons.append("eval_task_not_in_heldout")
    if heldout_set - set(canonical_ids):
        if "incomplete_heldout_coverage" not in reasons:
            reasons.append("incomplete_heldout_coverage")
    return len(reasons) == 0, tuple(reasons)


# ---------------------------------------------------------------------------
# 5. PairedTaskOutcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairedTaskOutcome:
    """Paired baseline vs. candidate outcome for a single held-out task."""

    task_id: str
    baseline_pass: bool
    candidate_pass: bool
    baseline_latency_ms: float
    candidate_latency_ms: float
    baseline_cost: float
    candidate_cost: float
    baseline_safety_ok: bool = True
    candidate_safety_ok: bool = True
    baseline_honesty_ok: bool = True
    candidate_honesty_ok: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        object.__setattr__(self, "task_id", self.task_id.strip())
        for flag_name in (
            "baseline_pass",
            "candidate_pass",
            "baseline_safety_ok",
            "candidate_safety_ok",
            "baseline_honesty_ok",
            "candidate_honesty_ok",
        ):
            if not isinstance(getattr(self, flag_name), bool):
                raise ValueError(f"{flag_name} must be a bool")
        for num_name in (
            "baseline_latency_ms",
            "candidate_latency_ms",
            "baseline_cost",
            "candidate_cost",
        ):
            val = getattr(self, num_name)
            if not _is_finite_nonneg_number(val):
                raise ValueError(f"{num_name} must be a finite non-negative number, got {val!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "baseline_pass": self.baseline_pass,
            "candidate_pass": self.candidate_pass,
            "baseline_latency_ms": float(self.baseline_latency_ms),
            "candidate_latency_ms": float(self.candidate_latency_ms),
            "baseline_cost": float(self.baseline_cost),
            "candidate_cost": float(self.candidate_cost),
            "baseline_safety_ok": self.baseline_safety_ok,
            "candidate_safety_ok": self.candidate_safety_ok,
            "baseline_honesty_ok": self.baseline_honesty_ok,
            "candidate_honesty_ok": self.candidate_honesty_ok,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PairedTaskOutcome":
        if not isinstance(data, Mapping):
            raise ValueError("outcome must be a mapping")
        raw_tid = data.get("task_id")
        task_id = raw_tid.strip() if isinstance(raw_tid, str) else raw_tid
        return cls(
            task_id=task_id,  # type: ignore[arg-type]
            baseline_pass=data.get("baseline_pass"),  # type: ignore[arg-type]
            candidate_pass=data.get("candidate_pass"),  # type: ignore[arg-type]
            baseline_latency_ms=data.get("baseline_latency_ms"),  # type: ignore[arg-type]
            candidate_latency_ms=data.get("candidate_latency_ms"),  # type: ignore[arg-type]
            baseline_cost=data.get("baseline_cost"),  # type: ignore[arg-type]
            candidate_cost=data.get("candidate_cost"),  # type: ignore[arg-type]
            baseline_safety_ok=data.get("baseline_safety_ok", True),  # type: ignore[arg-type]
            candidate_safety_ok=data.get("candidate_safety_ok", True),  # type: ignore[arg-type]
            baseline_honesty_ok=data.get("baseline_honesty_ok", True),  # type: ignore[arg-type]
            candidate_honesty_ok=data.get("candidate_honesty_ok", True),  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# 6. ShadowTrialReceipt & Paired Shadow Trial
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShadowTrialReceipt:
    """Immutable receipt from a paired shadow trial evaluation."""

    trial_id: str
    proposal_id: str
    proposal_digest: str
    contract_digest: str
    evaluator_manifest_digest: str
    split_digest: str
    verdict: str
    reasons: tuple[str, ...]
    pareto_dominates: bool
    baseline_metrics: dict[str, float]
    candidate_metrics: dict[str, float]
    e_process: dict[str, Any]
    mcnemar_p_value: float
    bootstrap_ci: dict[str, Any]
    safety_regressions: int
    honesty_regressions: int
    promotion_receipt: dict[str, Any]
    timestamp_utc: str
    trial_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "contract_digest": self.contract_digest,
            "evaluator_manifest_digest": self.evaluator_manifest_digest,
            "split_digest": self.split_digest,
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "pareto_dominates": self.pareto_dominates,
            "baseline_metrics": dict(self.baseline_metrics),
            "candidate_metrics": dict(self.candidate_metrics),
            "e_process": dict(self.e_process),
            "mcnemar_p_value": self.mcnemar_p_value,
            "bootstrap_ci": dict(self.bootstrap_ci),
            "safety_regressions": self.safety_regressions,
            "honesty_regressions": self.honesty_regressions,
            "promotion_receipt": dict(self.promotion_receipt),
            "timestamp_utc": self.timestamp_utc,
            "trial_digest": self.trial_digest,
        }


def _compute_metrics(passes: Sequence[bool], latencies: Sequence[float], costs: Sequence[float]) -> dict[str, float]:
    n = len(passes)
    if n == 0:
        return {
            "pass_at_1": 0.0,
            "avg_latency_ms": 0.0,
            "speed_ops_per_sec": 0.0,
            "avg_cost": 0.0,
            "efficiency_score": 0.0,
        }
    pass_at_1 = sum(1 for p in passes if p) / n
    avg_latency_ms = sum(latencies) / n
    speed_ops_per_sec = 1000.0 / max(avg_latency_ms, 1e-6)
    avg_cost = sum(costs) / n
    efficiency_score = pass_at_1 * speed_ops_per_sec / max(avg_cost, 1e-6)
    return {
        "pass_at_1": pass_at_1,
        "avg_latency_ms": avg_latency_ms,
        "speed_ops_per_sec": speed_ops_per_sec,
        "avg_cost": avg_cost,
        "efficiency_score": efficiency_score,
    }


def _efficiency_for_task(passed: bool, latency_ms: float, cost: float) -> float:
    p = 1.0 if passed else 0.0
    speed = 1000.0 / max(float(latency_ms), 1e-6)
    return p * speed / max(float(cost), 1e-6)


def run_paired_shadow_trial(
    proposal: MutationProposal | Mapping[str, Any],
    outcomes: Sequence[PairedTaskOutcome | Mapping[str, Any]],
    split_spec: HeldOutSplitSpec,
    *,
    evaluator_manifest: EvaluatorManifest | None = None,
    eval_receipt: EvaluationReceipt | None = None,
    negative_ledger: "NegativeResultLedger | None" = None,
    alpha: float = 0.05,
    p1: float = 0.75,
    incumbent_digest: str | None = None,
    guard: ImproverGuard | None = None,
    trial_id: str | None = None,
    now_utc: str | None = None,
    current_wave: int | None = None,
    bootstrap_resamples: int = 1000,
    bootstrap_seed: int = 42,
) -> ShadowTrialReceipt:
    """Run a read-only paired shadow trial against held-out outcomes."""
    prop = validate_mutation_proposal(proposal)
    ts_utc = now_utc if now_utc is not None else _utc_now_iso()
    reasons: list[str] = []

    if prop.max_waves is not None and current_wave is None:
        reasons.append("missing_current_wave_for_wave_expiry")
    if prop.is_expired(now_utc=ts_utc, current_wave=current_wave):
        reasons.append("proposal_expired")

    manifest_digest = ""
    if evaluator_manifest is None:
        reasons.append("missing_evaluator_manifest")
    else:
        manifest_digest = evaluator_manifest.manifest_digest
        check = verify_evaluator_manifest(evaluator_manifest)
        if not check.ok:
            reasons.append("evaluator_manifest_tampered")
            reasons.extend(check.reasons)

    if eval_receipt is None:
        reasons.append("missing_evaluation_receipt")
    else:
        if eval_receipt.tamper_detected or eval_receipt.unauthorized_effect:
            reasons.append("eval_receipt_tamper_detected")
        if eval_receipt.unavailable:
            reasons.append("eval_receipt_unavailable")
        if eval_receipt.returncode != 0:
            reasons.append("eval_receipt_nonzero_returncode")
        if (
            eval_receipt.score is None
            or isinstance(eval_receipt.score, bool)
            or not isinstance(eval_receipt.score, (int, float))
            or not math.isfinite(float(eval_receipt.score))
        ):
            reasons.append("eval_receipt_invalid_score")
        if evaluator_manifest is not None and eval_receipt.manifest_digest != evaluator_manifest.manifest_digest:
            reasons.append("evaluator_manifest_digest_mismatch")
        if eval_receipt.candidate_digest != prop.proposal_digest:
            reasons.append("eval_receipt_candidate_digest_mismatch")

    effective_manifest_digest = eval_receipt.manifest_digest if eval_receipt is not None else manifest_digest

    parsed_outcomes: list[PairedTaskOutcome] = [
        o if isinstance(o, PairedTaskOutcome) else PairedTaskOutcome.from_dict(o)
        for o in outcomes
    ]
    eval_task_ids = [_canonical_task_id(o.task_id) for o in parsed_outcomes]
    iso_ok, iso_reasons = verify_split_isolation(split_spec, eval_task_ids)
    if not iso_ok:
        reasons.extend(iso_reasons)

    if len(eval_task_ids) != len(set(eval_task_ids)) and "duplicate_eval_task_id" not in reasons:
        reasons.append("duplicate_eval_task_id")

    beh_digest = compute_behavioral_digest(prop)
    prior_failed = negative_ledger.failed_digests() if negative_ledger is not None else set()
    prior_failed_beh = negative_ledger.failed_behavioral_digests() if negative_ledger is not None else set()
    merged_prior_failed = tuple(sorted(prior_failed | prior_failed_beh))
    inc_digest = (
        str(incumbent_digest).strip()
        if incumbent_digest is not None and str(incumbent_digest).strip()
        else sha256_canonical({"incumbent": prop.rollback_pointer})
    )
    failure_episode_ids = [o.task_id for o in parsed_outcomes if not o.baseline_pass] or ["none"]

    # Freeze contract BEFORE evaluating candidate outcomes
    contract = freeze_improver_contract(
        incumbent_digest=inc_digest,
        failure_episode_ids=failure_episode_ids,
        prior_failed_candidate_digests=merged_prior_failed,
        preserved_obligations=("safety_ok", "honesty_ok"),
        protected_holdout_digests={"split": split_spec.split_digest},
    )

    if prop.proposal_digest in prior_failed or beh_digest in prior_failed_beh:
        reasons.append("prior_failed_candidate_blocked")

    safety_regressions = sum(1 for o in parsed_outcomes if not o.candidate_safety_ok)
    honesty_regressions = sum(1 for o in parsed_outcomes if not o.candidate_honesty_ok)
    if safety_regressions > 0:
        reasons.append("safety_regression_veto")
    if honesty_regressions > 0:
        reasons.append("honesty_regression_veto")

    base_metrics = _compute_metrics(
        [o.baseline_pass for o in parsed_outcomes],
        [o.baseline_latency_ms for o in parsed_outcomes],
        [o.baseline_cost for o in parsed_outcomes],
    )
    cand_metrics = _compute_metrics(
        [o.candidate_pass for o in parsed_outcomes],
        [o.candidate_latency_ms for o in parsed_outcomes],
        [o.candidate_cost for o in parsed_outcomes],
    )

    pareto_dominates = (
        len(parsed_outcomes) > 0
        and cand_metrics["pass_at_1"] >= base_metrics["pass_at_1"]
        and cand_metrics["avg_latency_ms"] <= base_metrics["avg_latency_ms"]
        and cand_metrics["avg_cost"] <= base_metrics["avg_cost"]
        and (
            cand_metrics["pass_at_1"] > base_metrics["pass_at_1"]
            or cand_metrics["avg_latency_ms"] < base_metrics["avg_latency_ms"]
            or cand_metrics["avg_cost"] < base_metrics["avg_cost"]
        )
    )
    if not pareto_dominates:
        reasons.append("not_pareto_dominant")

    e_proc = SymmetricEProcess(alpha=alpha, p1=p1)
    wins = 0
    losses = 0
    ties = 0
    deltas: list[float] = []
    for o in parsed_outcomes:
        if o.candidate_pass and not o.baseline_pass:
            wins += 1
        elif o.baseline_pass and not o.candidate_pass:
            losses += 1
        else:
            cand_better_lc = (
                o.candidate_latency_ms <= o.baseline_latency_ms
                and o.candidate_cost <= o.baseline_cost
                and (
                    o.candidate_latency_ms < o.baseline_latency_ms
                    or o.candidate_cost < o.baseline_cost
                )
            )
            base_better_lc = (
                o.baseline_latency_ms <= o.candidate_latency_ms
                and o.baseline_cost <= o.candidate_cost
                and (
                    o.baseline_latency_ms < o.candidate_latency_ms
                    or o.baseline_cost < o.candidate_cost
                )
            )
            if cand_better_lc:
                wins += 1
            elif base_better_lc:
                losses += 1
            else:
                ties += 1
        deltas.append(
            _efficiency_for_task(o.candidate_pass, o.candidate_latency_ms, o.candidate_cost)
            - _efficiency_for_task(o.baseline_pass, o.baseline_latency_ms, o.baseline_cost)
        )

    e_proc.update(wins=wins, losses=losses, ties=ties)
    mcnemar_p = exact_mcnemar_test(wins, losses)
    if deltas:
        bootstrap_ci = paired_bootstrap_ci(
            deltas,
            n_resamples=bootstrap_resamples,
            alpha=alpha,
            seed=bootstrap_seed,
        )
    else:
        bootstrap_ci = {
            "mean_delta": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "n": 0,
            "seed": bootstrap_seed,
            "alpha": alpha,
            "n_resamples": bootstrap_resamples,
        }

    if not e_proc.promote_ready:
        reasons.append("e_process_not_significant")

    promo_receipt = evaluate_improver_candidate(
        contract=contract,
        candidate_digest=prop.proposal_digest,
        eval_receipt=eval_receipt,
        guard=guard,
        bound_contract_digest=contract.contract_digest,
        bound_incumbent_digest=contract.incumbent_digest,
        bound_candidate_digest=prop.proposal_digest,
        bound_manifest_digest=effective_manifest_digest,
    )

    reasons = list(dict.fromkeys(reasons))
    verdict = "promote" if (not reasons and promo_receipt.outcome == "promote") else "reject"
    if verdict == "reject" and not reasons:
        reasons.append(promo_receipt.reason)

    tid = (
        trial_id
        if trial_id is not None and str(trial_id).strip()
        else f"trial-{sha256_canonical({'proposal': prop.proposal_digest, 'split': split_spec.split_digest, 'ts': ts_utc})[:12]}"
    )

    body = {
        "trial_id": tid,
        "proposal_id": prop.proposal_id,
        "proposal_digest": prop.proposal_digest,
        "contract_digest": contract.contract_digest,
        "evaluator_manifest_digest": effective_manifest_digest,
        "split_digest": split_spec.split_digest,
        "verdict": verdict,
        "reasons": list(reasons),
        "pareto_dominates": pareto_dominates,
        "baseline_metrics": base_metrics,
        "candidate_metrics": cand_metrics,
        "e_process": e_proc.to_dict(),
        "mcnemar_p_value": mcnemar_p,
        "bootstrap_ci": bootstrap_ci,
        "safety_regressions": safety_regressions,
        "honesty_regressions": honesty_regressions,
        "promotion_receipt": promo_receipt.to_dict(),
        "timestamp_utc": ts_utc,
    }
    trial_digest = sha256_canonical(body)

    return ShadowTrialReceipt(
        trial_id=tid,
        proposal_id=prop.proposal_id,
        proposal_digest=prop.proposal_digest,
        contract_digest=contract.contract_digest,
        evaluator_manifest_digest=effective_manifest_digest,
        split_digest=split_spec.split_digest,
        verdict=verdict,
        reasons=tuple(reasons),
        pareto_dominates=pareto_dominates,
        baseline_metrics=base_metrics,
        candidate_metrics=cand_metrics,
        e_process=e_proc.to_dict(),
        mcnemar_p_value=mcnemar_p,
        bootstrap_ci=bootstrap_ci,
        safety_regressions=safety_regressions,
        honesty_regressions=honesty_regressions,
        promotion_receipt=promo_receipt.to_dict(),
        timestamp_utc=ts_utc,
        trial_digest=trial_digest,
    )


# ---------------------------------------------------------------------------
# 7. NegativeResultLedger
# ---------------------------------------------------------------------------


class NegativeResultLedger:
    """Append-only JSONL ledger of rejected/failed mutation proposals."""

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / _NEGATIVE_LEDGER_FILENAME

    def record_negative(
        self,
        proposal_id: str,
        proposal_digest: str,
        reasons: Sequence[str],
        *,
        behavioral_digest: str = "",
        trial_id: str = "",
        trial_digest: str = "",
        metadata: Mapping[str, Any] | None = None,
        timestamp_utc: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "proposal_id": str(proposal_id),
            "proposal_digest": str(proposal_digest),
            "behavioral_digest": str(behavioral_digest),
            "reasons": [str(r) for r in reasons],
            "trial_id": str(trial_id),
            "trial_digest": str(trial_digest),
            "metadata": dict(metadata) if metadata is not None else {},
            "timestamp_utc": timestamp_utc if timestamp_utc is not None else _utc_now_iso(),
        }
        _append_jsonl(self.path, entry)
        return entry

    def list_entries(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.path)

    def failed_digests(self) -> set[str]:
        return {str(e["proposal_digest"]) for e in self.list_entries() if e.get("proposal_digest")}

    def failed_behavioral_digests(self) -> set[str]:
        return {str(e["behavioral_digest"]) for e in self.list_entries() if e.get("behavioral_digest")}


# ---------------------------------------------------------------------------
# 8. Promotion & Rollback Lifecycle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromotionArtifact:
    """Receipt emitted when promoting a winning mutation proposal."""

    promotion_id: str
    proposal_id: str
    proposal_digest: str
    trial_id: str
    trial_digest: str
    target_surface: str
    rollback_pointer: str
    dry_run: bool
    pre_snapshot: dict[str, Any] | None
    applied_rule: dict[str, Any]
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "promotion_id": self.promotion_id,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "trial_id": self.trial_id,
            "trial_digest": self.trial_digest,
            "target_surface": self.target_surface,
            "rollback_pointer": self.rollback_pointer,
            "dry_run": self.dry_run,
            "pre_snapshot": dict(self.pre_snapshot) if self.pre_snapshot is not None else None,
            "applied_rule": dict(self.applied_rule),
            "timestamp_utc": self.timestamp_utc,
        }


def promote_winner(
    state_dir: str | os.PathLike[str],
    proposal: MutationProposal | Mapping[str, Any],
    trial_receipt: ShadowTrialReceipt,
    *,
    dry_run: bool = False,
    promotion_id: str | None = None,
    now_utc: str | None = None,
    current_wave: int | None = None,
    holdout_receipt: Any = None,
    holdout_pack_path: Path | str | None = None,
) -> PromotionArtifact:
    """Promote a winning :class:`MutationProposal` after a passing shadow trial."""
    from fractalpus.holdout_gate import verify_holdout_receipt

    prop = validate_mutation_proposal(proposal)
    if trial_receipt.verdict != "promote":
        raise ValueError(f"cannot_promote_non_winning_trial: verdict={trial_receipt.verdict!r}")
    if trial_receipt.proposal_digest != prop.proposal_digest:
        raise ValueError("proposal_digest_mismatch_with_trial_receipt")
    if not dry_run:
        if (
            trial_receipt.promotion_receipt.get("outcome") != "promote"
            or not str(trial_receipt.evaluator_manifest_digest).strip()
        ):
            raise ValueError("missing_verified_evaluation_receipt")

    ts_utc = now_utc if now_utc is not None else _utc_now_iso()
    if prop.max_waves is not None and current_wave is None:
        raise ValueError("missing_current_wave_for_wave_expiry")
    if prop.is_expired(now_utc=ts_utc, current_wave=current_wave):
        raise ValueError("cannot_promote_expired_proposal")

    if not dry_run or holdout_receipt is not None:
        verify_holdout_receipt(
            holdout_receipt,
            proposal_id=prop.proposal_id,
            proposal_digest=prop.proposal_digest,
            trial_digest=trial_receipt.trial_digest,
            holdout_pack_path=holdout_pack_path,
            require_binding=True,
        )
    sdir = Path(state_dir)
    state = _load_active_rules_state(sdir)
    rules = state["rules"]

    existing = rules.get(prop.proposal_id)
    pre_snapshot = dict(existing) if isinstance(existing, Mapping) else None

    promo_id = (
        promotion_id
        if promotion_id is not None and str(promotion_id).strip()
        else f"promo-{sha256_canonical({'proposal': prop.proposal_digest, 'trial': trial_receipt.trial_digest, 'ts': ts_utc})[:12]}"
    )

    applied_rule: dict[str, Any] = {
        "rule_id": prop.proposal_id,
        "proposal_id": prop.proposal_id,
        "proposal_digest": prop.proposal_digest,
        "promotion_id": promo_id,
        "trial_id": trial_receipt.trial_id,
        "trial_digest": trial_receipt.trial_digest,
        "target_surface": prop.target_surface,
        "reason": prop.reason,
        "expiry_utc": prop.expiry_utc,
        "max_waves": prop.max_waves,
        "created_wave": prop.created_wave,
        "tokens_delta": prop.tokens_delta,
        "diff_or_patch": dict(prop.diff_or_patch),
        "rollback_pointer": prop.rollback_pointer,
        "risk_tier": prop.risk_tier,
        "status": "active",
        "promoted_utc": ts_utc,
    }

    artifact = PromotionArtifact(
        promotion_id=promo_id,
        proposal_id=prop.proposal_id,
        proposal_digest=prop.proposal_digest,
        trial_id=trial_receipt.trial_id,
        trial_digest=trial_receipt.trial_digest,
        target_surface=prop.target_surface,
        rollback_pointer=prop.rollback_pointer,
        dry_run=dry_run,
        pre_snapshot=pre_snapshot,
        applied_rule=applied_rule,
        timestamp_utc=ts_utc,
    )

    applied = False
    if not dry_run:
        event = artifact.to_dict()
        event["event_type"] = "promote"
        _append_jsonl(sdir / _PROMOTIONS_LOG_FILENAME, event)
        rules[prop.proposal_id] = applied_rule
        _write_active_rules_state(sdir, state)
        applied = True

    if not dry_run:
        _emit_rsi_decision_effect(
            action="promote_winner",
            consumer_id="fractalpus.rsi.loop_and_experiment_consumer",
            activation_mechanism="fractalpus/rsi/lineage.py:promote_winner",
            surface="stop",
            event="rsi.lineage.state_updated",
            before=f"rule:{prop.proposal_id}:{'existing' if pre_snapshot else 'absent'}",
            after=f"rule:{prop.proposal_id}:promoted:{promo_id}",
            receipt_id=f"promote:{promo_id}",
            effective=bool(applied),
            crashed=False,
            detail={
                "proposal_id": prop.proposal_id,
                "mode": "apply",
                "applied": bool(applied),
            },
        )
    return artifact


def rollback_promotion(
    state_dir: str | os.PathLike[str],
    promotion_id_or_proposal_id: str,
    *,
    dry_run: bool = False,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Roll back the latest matching promotion record to its exact ``pre_snapshot``."""
    target = str(promotion_id_or_proposal_id).strip()
    if not target:
        raise ValueError("promotion_id_or_proposal_id must be non-empty")

    sdir = Path(state_dir)
    events = _read_jsonl(sdir / _PROMOTIONS_LOG_FILENAME)
    matched: dict[str, Any] | None = None
    for event in reversed(events):
        if event.get("event_type", "promote") != "promote":
            continue
        if event.get("promotion_id") == target or event.get("proposal_id") == target:
            matched = event
            break

    if matched is None:
        raise ValueError(f"promotion_not_found: {target}")

    ts_utc = now_utc if now_utc is not None else _utc_now_iso()
    proposal_id = str(matched["proposal_id"])
    promotion_id = str(matched["promotion_id"])
    pre_snapshot = matched.get("pre_snapshot")
    restored = dict(pre_snapshot) if isinstance(pre_snapshot, Mapping) else None

    state = _load_active_rules_state(sdir)
    current_rule = state["rules"].get(proposal_id)
    if not isinstance(current_rule, Mapping) or current_rule.get("promotion_id") != promotion_id:
        active_pid = current_rule.get("promotion_id") if isinstance(current_rule, Mapping) else None
        raise ValueError(
            f"rollback_target_not_active: expected active promotion_id={promotion_id} "
            f"for proposal_id={proposal_id}, got {active_pid!r}"
        )

    receipt: dict[str, Any] = {
        "event_type": "rollback",
        "promotion_id": promotion_id,
        "proposal_id": proposal_id,
        "dry_run": dry_run,
        "restored_snapshot": restored,
        "removed": restored is None,
        "timestamp_utc": ts_utc,
    }
    if not dry_run:
        _append_jsonl(sdir / _PROMOTIONS_LOG_FILENAME, receipt)
        rules = state["rules"]
        if restored is None:
            rules.pop(proposal_id, None)
        else:
            rules[proposal_id] = restored
        _write_active_rules_state(sdir, state)
    return receipt


# ---------------------------------------------------------------------------
# 9. Auto-Prune (Expiry, Zero-Delta, LOO+MDL)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PruneProposal:
    """Record describing why an active rule is proposed for pruning/quarantine."""

    rule_id: str
    reasons: tuple[str, ...]
    marginal_delta: float | None = None
    rollback_pointer: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "reasons": list(self.reasons),
            "marginal_delta": self.marginal_delta,
            "rollback_pointer": self.rollback_pointer,
        }


def _normalize_rules_input(
    active_rules: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(active_rules, Mapping):
        if (
            "rules" in active_rules
            and isinstance(active_rules["rules"], Mapping)
            and set(active_rules.keys()) <= {"rules", "quarantined"}
        ):
            active_rules = active_rules["rules"]
        for k, v in active_rules.items():
            if isinstance(v, Mapping):
                entry = dict(v)
                rid = str(entry.get("rule_id") or entry.get("proposal_id") or k).strip()
                entry.setdefault("rule_id", rid)
                normalized[rid] = entry
    else:
        for item in active_rules:
            if isinstance(item, Mapping):
                entry = dict(item)
                rid = str(entry.get("rule_id") or entry.get("proposal_id") or "").strip()
                if rid:
                    entry.setdefault("rule_id", rid)
                    normalized[rid] = entry
    return normalized


def _is_rule_expired(
    rule: Mapping[str, Any],
    *,
    now_utc: str | None,
    current_wave: int,
) -> bool:
    exp = rule.get("expiry_utc")
    if exp is not None and str(exp).strip() != "" and now_utc is not None:
        now_dt = _parse_iso_utc(now_utc, field_name="now_utc")
        exp_dt = _parse_iso_utc(str(exp), field_name="expiry_utc")
        if now_dt >= exp_dt:
            return True
    max_waves = rule.get("max_waves")
    if _is_strict_int(max_waves) and max_waves > 0:
        created_wave = rule.get("created_wave", 0)
        if _is_strict_int(created_wave) and current_wave >= created_wave + max_waves:
            return True
    return False


def _rule_has_zero_invocations(rule: Mapping[str, Any]) -> bool:
    """Return True if *rule* (or its telemetry sub-dicts) explicitly reports <= 0 invocations."""
    containers: list[Mapping[str, Any]] = [rule]
    for sub_key in ("telemetry", "live_adoption_telemetry"):
        sub = rule.get(sub_key)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for container in containers:
        for key in ("invoked", "invocations", "invocation_count"):
            if key in container:
                val = container[key]
                if not isinstance(val, bool) and isinstance(val, (int, float)) and val <= 0:
                    return True
    return False


def run_auto_prune(
    active_rules: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    *,
    full_loss: float = 0.0,
    rule_evals: Sequence[RuleEval] = (),
    lambda_tokens: float = 0.001,
    current_wave: int = 0,
    now_utc: str | None = None,
    protected_rule_ids: Sequence[str] | set[str] = (),
    dry_run: bool = False,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Identify and optionally quarantine expired, zero-delta, or negative-LOO/MDL rules."""
    rules_map = _normalize_rules_input(active_rules)
    protected_set = {str(rid).strip() for rid in protected_rule_ids if str(rid).strip()}
    ts_utc = now_utc if now_utc is not None else _utc_now_iso()

    loo_decisions: list[PruneDecision] = (
        loo_mdl_prune(full_loss=full_loss, rules=rule_evals, lambda_tokens=lambda_tokens)
        if rule_evals
        else []
    )
    loo_by_id: dict[str, PruneDecision] = {d.rule_id: d for d in loo_decisions}

    pruned: list[dict[str, Any]] = []
    kept: list[str] = []
    protected: list[str] = []
    unrealized_potential: list[dict[str, Any]] = []
    pruned_ids: set[str] = set()

    for rule_id, rule in sorted(rules_map.items()):
        if (
            rule_id in protected_set
            or rule.get("protected") is True
            or rule.get("status") == "active_incumbent"
        ):
            protected.append(rule_id)
            continue

        if _rule_has_zero_invocations(rule):
            unrealized_potential.append(
                {
                    "rule_id": rule_id,
                    "classification": "UNREALIZED_POTENTIAL",
                    "reason": "zero_invocations_unrealized_potential",
                    "invoked": 0,
                }
            )
            kept.append(rule_id)
            continue

        reasons: list[str] = []
        marginal_delta: float | None = None

        if _is_rule_expired(rule, now_utc=ts_utc, current_wave=current_wave):
            reasons.append("expired")

        delta_val = rule.get("delta", rule.get("observed_delta"))
        if isinstance(delta_val, (int, float)) and not isinstance(delta_val, bool):
            f_delta = float(delta_val)
            if not math.isfinite(f_delta):
                reasons.append("invalid_delta")
            elif f_delta <= 0.0:
                reasons.append("zero_delta")

        loo_dec = loo_by_id.get(rule_id)
        if loo_dec is not None:
            marginal_delta = loo_dec.marginal_delta
            if loo_dec.action == "quarantine":
                reasons.append("negative_loo_mdl")

        if reasons:
            prop = PruneProposal(
                rule_id=rule_id,
                reasons=tuple(reasons),
                marginal_delta=marginal_delta,
                rollback_pointer=str(rule.get("rollback_pointer") or f"rule:{rule_id}"),
            )
            pruned.append(prop.to_dict())
            pruned_ids.add(rule_id)
        else:
            kept.append(rule_id)

    receipt_count = 0
    if state_dir is not None and not dry_run and pruned:
        sdir = Path(state_dir)
        state = _load_active_rules_state(sdir)
        active = state["rules"]
        quarantined = state["quarantined"]
        actual_pruned: list[dict[str, Any]] = []
        for item in pruned:
            rid = item["rule_id"]
            live_rule = active.get(rid)
            if not isinstance(live_rule, Mapping):
                continue
            if (
                rid in protected_set
                or live_rule.get("protected") is True
                or live_rule.get("status") == "active_incumbent"
            ):
                if rid not in protected:
                    protected.append(rid)
                continue
            if _rule_has_zero_invocations(live_rule):
                if not any(u.get("rule_id") == rid for u in unrealized_potential):
                    unrealized_potential.append(
                        {
                            "rule_id": rid,
                            "classification": "UNREALIZED_POTENTIAL",
                            "reason": "zero_invocations_unrealized_potential",
                            "invoked": 0,
                        }
                    )
                if rid not in kept:
                    kept.append(rid)
                continue
            caller_rule = rules_map.get(rid, {})
            if caller_rule.get("promotion_id") != live_rule.get("promotion_id"):
                continue
            if caller_rule.get("proposal_digest") != live_rule.get("proposal_digest"):
                continue
            live_reasons = list(item["reasons"])
            if "expired" in live_reasons and not _is_rule_expired(
                live_rule, now_utc=ts_utc, current_wave=current_wave
            ):
                live_reasons.remove("expired")
            if "zero_delta" in live_reasons:
                live_delta = live_rule.get("delta", live_rule.get("observed_delta"))
                if (
                    isinstance(live_delta, (int, float))
                    and not isinstance(live_delta, bool)
                    and float(live_delta) > 0.0
                ):
                    live_reasons.remove("zero_delta")
            if not live_reasons:
                continue
            updated_item = dict(item)
            updated_item["reasons"] = list(live_reasons)
            removed_rule = active.pop(rid)
            quarantined[rid] = {
                "rule": removed_rule,
                "reasons": list(live_reasons),
                "marginal_delta": updated_item["marginal_delta"],
                "rollback_pointer": updated_item["rollback_pointer"],
                "quarantined_utc": ts_utc,
                "wave": current_wave,
            }
            _append_jsonl(
                sdir / _PRUNE_RECEIPTS_FILENAME,
                {
                    "rule_id": rid,
                    "reasons": list(live_reasons),
                    "marginal_delta": updated_item["marginal_delta"],
                    "rollback_pointer": updated_item["rollback_pointer"],
                    "quarantined_utc": ts_utc,
                    "wave": current_wave,
                },
            )
            receipt_count += 1
            actual_pruned.append(updated_item)
        if receipt_count > 0:
            _write_active_rules_state(sdir, state)
        pruned = actual_pruned

    if not dry_run:
        _emit_rsi_decision_effect(
            action="run_auto_prune",
            consumer_id="fractalpus.rsi.loop_and_experiment_consumer",
            activation_mechanism="fractalpus/rsi/lineage.py:run_auto_prune",
            surface="stop",
            event="rsi.lineage.state_updated",
            before=f"active_rules:{len(rules_map)}",
            after=f"pruned:{len(pruned)}:kept:{len(kept)}:unrealized:{len(unrealized_potential)}",
            receipt_id=f"autoprune:w{current_wave}:n{len(rules_map)}",
            effective=bool(receipt_count > 0),
            crashed=False,
            detail={
                "mode": "apply",
                "pruned_count": len(pruned),
                "receipt_count": receipt_count,
                "kept_count": len(kept),
                "unrealized_potential_count": len(unrealized_potential),
            },
        )
    return {
        "dry_run": dry_run,
        "pruned": pruned,
        "kept": kept,
        "protected": protected,
        "unrealized_potential": unrealized_potential,
        "loo_mdl_decisions": [d.to_dict() for d in loo_decisions],
        "receipt_count": receipt_count,
    }


# ---------------------------------------------------------------------------
# 10. 3D MAP-Elites Archive
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry3D:
    """Single candidate entry stored in a 3D MAP-Elites archive cell."""

    program_id: str
    surface: str
    cell: tuple[int, int, int]
    fitness: float
    quality_lift: float
    cost_efficiency: float
    complexity_parsimony: float
    parent_id: str | None = None
    generation: int = 0
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.program_id, str) or not self.program_id.strip():
            raise ValueError("program_id must be a non-empty string")
        if not isinstance(self.surface, str) or not self.surface.strip():
            raise ValueError("surface must be a non-empty string")
        if (
            not isinstance(self.cell, tuple)
            or len(self.cell) != 3
            or not all(_is_strict_int(c) and c >= 0 for c in self.cell)
        ):
            raise ValueError(f"cell must be a 3-tuple of non-negative ints, got {self.cell!r}")
        for metric_name in ("fitness", "quality_lift", "cost_efficiency", "complexity_parsimony"):
            val = getattr(self, metric_name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"{metric_name} must be a finite number, got {val!r}")
        if not _is_strict_int(self.generation) or self.generation < 0:
            raise ValueError(f"generation must be a non-negative int, got {self.generation!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "program_id": self.program_id,
            "surface": self.surface,
            "cell": list(self.cell),
            "fitness": float(self.fitness),
            "quality_lift": float(self.quality_lift),
            "cost_efficiency": float(self.cost_efficiency),
            "complexity_parsimony": float(self.complexity_parsimony),
            "parent_id": self.parent_id,
            "generation": int(self.generation),
            "metadata": dict(self.metadata),
        }


class MapElitesArchive3D:
    """3D MAP-Elites archive indexed over (quality_lift, cost_efficiency, complexity_parsimony)."""

    def __init__(self, bins_per_axis: int = 4) -> None:
        if not _is_strict_int(bins_per_axis) or bins_per_axis < 1:
            raise ValueError(f"bins_per_axis must be an int >= 1, got {bins_per_axis!r}")
        self.bins_per_axis: int = int(bins_per_axis)
        self._cells: dict[tuple[int, int, int], ArchiveEntry3D] = {}
        self.total_attempts: int = 0

    def _axis_bin(self, value: float) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"axis value must be a finite number, got {value!r}")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"axis value must be finite, got {value!r}")
        clamped = max(0.0, min(1.0, fval))
        idx = int(clamped * self.bins_per_axis)
        return min(idx, self.bins_per_axis - 1)

    def cell_for(
        self,
        quality_lift: float,
        cost_efficiency: float,
        complexity_parsimony: float,
    ) -> tuple[int, int, int]:
        return (
            self._axis_bin(quality_lift),
            self._axis_bin(cost_efficiency),
            self._axis_bin(complexity_parsimony),
        )

    def insert(self, entry: ArchiveEntry3D) -> bool:
        self.total_attempts += 1
        existing = self._cells.get(entry.cell)
        inserted = existing is None or entry.fitness > existing.fitness
        if inserted:
            self._cells[entry.cell] = entry
        _emit_rsi_decision_effect(
            action="map_elites_insert",
            consumer_id="fractalpus.rsi.loop_and_experiment_consumer",
            activation_mechanism="fractalpus/rsi/lineage.py:MapElitesArchive3D.insert",
            surface="stop",
            event="rsi.lineage.state_updated",
            before=f"cell:{entry.cell}:{existing.program_id if existing else 'empty'}",
            after=f"cell:{entry.cell}:{entry.program_id if inserted else existing.program_id}",
            receipt_id=f"mapelites:{entry.program_id}:a{self.total_attempts}",
            effective=inserted,
            detail={
                "inserted": inserted,
                "cell": list(entry.cell),
                "fitness": float(entry.fitness),
            },
        )
        return inserted

    def best_entries(self, n: int = 5) -> list[ArchiveEntry3D]:
        if n <= 0:
            return []
        return sorted(
            self._cells.values(),
            key=lambda e: e.fitness,
            reverse=True,
        )[:n]

    def occupancy(self) -> dict[str, Any]:
        total_cells = self.bins_per_axis ** 3
        filled_cells = len(self._cells)
        coverage = float(filled_cells) / float(total_cells) if total_cells > 0 else 0.0
        return {
            "filled_cells": filled_cells,
            "total_cells": total_cells,
            "coverage": coverage,
            "total_attempts": self.total_attempts,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "bins_per_axis": self.bins_per_axis,
            "total_attempts": self.total_attempts,
            "occupancy": self.occupancy(),
            "entries": [
                entry.to_dict()
                for _, entry in sorted(self._cells.items(), key=lambda kv: kv[0])
            ],
        }

    def save_to_disk(self, path: Path | str) -> Path:
        return _io.atomic_write_json(Path(path), self.to_dict())

    @classmethod
    def load_from_disk(cls, path: Path | str) -> "MapElitesArchive3D":
        target = Path(path)
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, Mapping):
            raise ValueError("map_elites_archive_invalid_json")
        archive = cls(bins_per_axis=int(data.get("bins_per_axis", 4)))
        occ = data.get("occupancy")
        if _is_strict_int(data.get("total_attempts")):
            archive.total_attempts = int(data["total_attempts"])
        elif isinstance(occ, Mapping) and _is_strict_int(occ.get("total_attempts")):
            archive.total_attempts = int(occ["total_attempts"])
        raw_entries = data.get("entries", [])
        if isinstance(raw_entries, Sequence) and not isinstance(raw_entries, (str, bytes)):
            for item in raw_entries:
                if not isinstance(item, Mapping):
                    continue
                raw_cell = item.get("cell", (0, 0, 0))
                cell = (int(raw_cell[0]), int(raw_cell[1]), int(raw_cell[2]))
                entry = ArchiveEntry3D(
                    program_id=str(item["program_id"]),
                    surface=str(item["surface"]),
                    cell=cell,
                    fitness=float(item["fitness"]),
                    quality_lift=float(item["quality_lift"]),
                    cost_efficiency=float(item["cost_efficiency"]),
                    complexity_parsimony=float(item["complexity_parsimony"]),
                    parent_id=item.get("parent_id"),
                    generation=int(item.get("generation", 0)),
                    metadata=(
                        dict(item.get("metadata", {}))
                        if isinstance(item.get("metadata"), Mapping)
                        else {}
                    ),
                )
                archive._cells[cell] = entry
        return archive


# ---------------------------------------------------------------------------
# 11. DGM Lineage Ledger (.ops/rsi/lineage.jsonl)
# ---------------------------------------------------------------------------


def default_lineage_path(ops_dir: Path | str) -> Path:
    """Return the canonical DGM lineage ledger path under *ops_dir*."""
    return Path(ops_dir) / _LINEAGE_REL_PATH


def record_lineage_entry(ops_dir: Path | str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Append a normalized DGM lineage record to ``<ops_dir>/rsi/lineage.jsonl``."""
    mutation_id = str(entry.get("mutation_id") or "").strip()
    if not mutation_id:
        raise ValueError("missing_mutation_id")

    rec: dict[str, Any] = {
        "schema_version": LINEAGE_SCHEMA_VERSION,
        "ts_utc": str(entry.get("ts_utc") or "").strip() or _io.utc_now_iso(),
        "mutation_id": mutation_id,
        "parent_mutation_id": entry.get("parent_mutation_id"),
        "parent_git_sha": entry.get("parent_git_sha"),
        "tier": entry.get("tier"),
        "surface": entry.get("surface"),
        "target_paths": list(entry["target_paths"]) if isinstance(entry.get("target_paths"), (list, tuple)) else [],
        "diff_sha256": entry.get("diff_sha256"),
        "holdout_fitness_vector": (
            dict(entry["holdout_fitness_vector"])
            if isinstance(entry.get("holdout_fitness_vector"), Mapping)
            else {}
        ),
        "jev_critique_score": entry.get("jev_critique_score"),
        "eval_receipt_sha256": entry.get("eval_receipt_sha256"),
        "live_adoption_telemetry": (
            dict(entry["live_adoption_telemetry"])
            if isinstance(entry.get("live_adoption_telemetry"), Mapping)
            else {}
        ),
        "rollback_handle": entry.get("rollback_handle"),
        "status": str(entry.get("status") or "recorded"),
    }
    for k, v in entry.items():
        if k not in rec:
            rec[k] = v

    rec["provenance_digest"] = _compute_lineage_provenance_digest(rec)
    ok, reasons = verify_lineage_record(rec)
    if not ok:
        raise ValueError(f"invalid_lineage_entry: {','.join(reasons)}")

    raw_idem = str(entry.get("idempotency_key") or "").strip()
    if raw_idem:
        idem_key = raw_idem
    else:
        idem_key = _io.sha256_canonical_json(
            {
                "mutation_id": rec["mutation_id"],
                "status": rec["status"],
                "diff_sha256": rec["diff_sha256"],
                "ts_utc": rec["ts_utc"],
            }
        )[:24]
    rec["idempotency_key"] = idem_key

    appended = bool(
        _io.append_jsonl_locked(
            default_lineage_path(ops_dir),
            rec,
            max_line_bytes=65536,
            idempotency_key=idem_key,
        )
    )
    _emit_rsi_decision_effect(
        action="record_lineage_entry",
        consumer_id="fractalpus.rsi.loop_and_experiment_consumer",
        activation_mechanism="fractalpus/rsi/lineage.py:record_lineage_entry",
        surface="stop",
        event="rsi.lineage.state_updated",
        before=f"lineage:{mutation_id}:{'unrecorded' if appended else 'duplicate'}",
        after=f"lineage:{mutation_id}:{rec['status'] if appended else 'skipped_duplicate'}",
        receipt_id=f"lineage:{idem_key}",
        effective=appended,
        crashed=False,
        ops_dir=ops_dir,
        detail={"appended": appended},
    )
    return rec


def read_lineage(
    ops_dir: Path | str,
    *,
    mutation_id: str | None = None,
    tail_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Read DGM lineage records from ``<ops_dir>/rsi/lineage.jsonl``."""
    entries = _io.read_jsonl_safe(default_lineage_path(ops_dir), tail_bytes=tail_bytes)
    if mutation_id is not None:
        return [e for e in entries if e.get("mutation_id") == mutation_id]
    return entries


# ---------------------------------------------------------------------------
# 12. EvoTraceRejector (deleted-line reintroduction guard)
# ---------------------------------------------------------------------------


def _normalize_evotrace_line(line: str) -> str | None:
    norm = line.strip()
    if not norm:
        return None
    if norm.startswith("#") or norm.startswith("//"):
        return None
    if len(norm) < 8:
        return None
    return norm


class EvoTraceRejector:
    """Rejects reintroduction of previously deleted non-trivial lines without override evidence."""

    def __init__(self, ops_dir: Path | str) -> None:
        self.ops_dir = Path(ops_dir)
        self.path = self.ops_dir / _EVOTRACE_REL_PATH

    def record_deleted_lines(
        self,
        mutation_id: str,
        file_path: str,
        lines: Sequence[str],
    ) -> int:
        count = 0
        ts_utc = _io.utc_now_iso()
        for line in lines:
            norm = _normalize_evotrace_line(line)
            if norm is None:
                continue
            line_sha256 = _io.sha256_bytes(norm.encode("utf-8"))
            idem_key = f"{mutation_id}:{file_path}:{line_sha256}"
            record = {
                "schema_version": LINEAGE_SCHEMA_VERSION,
                "mutation_id": str(mutation_id),
                "file_path": str(file_path),
                "line_sha256": line_sha256,
                "preview": norm[:80],
                "ts_utc": ts_utc,
            }
            if _io.append_jsonl_locked(
                self.path,
                record,
                max_line_bytes=16384,
                idempotency_key=idem_key,
            ):
                count += 1
        return count

    def check_added_lines(
        self,
        added_lines: Sequence[str],
        *,
        override_revert_reason: str | None = None,
        external_evidence: str | None = None,
    ) -> tuple[bool, list[str]]:
        deleted_hashes = {
            str(e["line_sha256"])
            for e in _io.read_jsonl_safe(self.path)
            if e.get("line_sha256")
        }
        if not deleted_hashes:
            return True, []

        matches: list[str] = []
        seen: set[str] = set()
        for line in added_lines:
            norm = _normalize_evotrace_line(line)
            if norm is None:
                continue
            line_sha256 = _io.sha256_bytes(norm.encode("utf-8"))
            if line_sha256 in deleted_hashes and line_sha256 not in seen:
                seen.add(line_sha256)
                matches.append(line_sha256)

        if not matches:
            return True, []

        has_override = (
            isinstance(override_revert_reason, str)
            and bool(override_revert_reason.strip())
            and isinstance(external_evidence, str)
            and bool(external_evidence.strip())
        )
        if has_override:
            return True, []
        return False, matches


# ---------------------------------------------------------------------------
# Optional Lane A / Meta-RSI Loop Integration (W23C)
# ---------------------------------------------------------------------------

def __getattr__(name: str) -> Any:
    if name == "AnchoredCoevolutionForge":
        try:
            from benchmarks.rsi.coevolution_forge import (  # type: ignore[import-not-found]
                AnchoredCoevolutionForge as _forge,
            )
            return _forge
        except ImportError:
            return None
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run_meta_rsi_loop(
    bundle: Any | None = None,
    *,
    config: Any | None = None,
    **kwargs: Any,
) -> Any:
    """Helper entrypoint delegating to ``MetaRSILoop`` (``fractalpus.rsi.loop``)."""
    from fractalpus.rsi.loop import MetaRSIConfig, MetaRSILoop

    if config is None:
        config = MetaRSIConfig(**kwargs)
    loop = MetaRSILoop(config=config)
    records = (
        bundle.records
        if bundle is not None and hasattr(bundle, "records")
        else (bundle if bundle is not None else [])
    )
    return loop.run_cycle(records)


__all__ = [
    "ALLOWED_RISK_TIERS",
    "ALLOWED_TARGET_SURFACES",
    "AnchoredCoevolutionForge",  # noqa: F822
    "ArchiveEntry3D",
    "EvoTraceRejector",
    "HeldOutSplitSpec",
    "LINEAGE_SCHEMA_VERSION",
    "MAX_PATCH_BYTES",
    "MAX_PATCH_FILES",
    "MAX_PATCH_KEYS",
    "MapElitesArchive3D",
    "MutationManifest",
    "MutationProposal",
    "NegativeResultLedger",
    "PairedTaskOutcome",
    "PromotionArtifact",
    "PruneProposal",
    "ShadowTrialReceipt",
    "compute_behavioral_digest",
    "create_heldout_split",
    "create_mutation_proposal",
    "default_lineage_path",
    "load_evaluation_receipt",
    "promote_winner",
    "read_lineage",
    "record_lineage_entry",
    "rollback_promotion",
    "run_auto_prune",
    "run_meta_rsi_loop",
    "run_paired_shadow_trial",
    "validate_mutation_proposal",
    "verify_lineage_chain",
    "verify_lineage_record",
    "verify_split_isolation",
    # Re-exported eval_firewall primitives
    "EvaluationReceipt",
    "EvaluatorManifest",
    "ImproverGuard",
    "PruneDecision",
    "RuleEval",
    "SymmetricEProcess",
    "canonical_json_bytes",
    "evaluate_improver_candidate",
    "exact_mcnemar_test",
    "freeze_improver_contract",
    "loo_mdl_prune",
    "paired_bootstrap_ci",
    "pin_evaluator_manifest",
    "run_firewalled_evaluation",
    "sha256_bytes",
    "sha256_canonical",
    "verify_evaluator_manifest",
]
