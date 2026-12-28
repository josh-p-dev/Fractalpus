"""Post-wave consolidation autowirer for 5 core self-improvement organs.

Pure Python 3.10+ stdlib-only orchestrator (zero third-party deps, zero invented
concurrency/slot caps). Directly wires and runs:
  1. VerifierBrierEngine (fractalpus.epistemic_calibration.verifier_brier_engine)
  2. NegativeLedgerAntibodies (fractalpus.immune.negative_ledger_antibodies)
  3. ShinkaNoveltyUCB1 (fractalpus.evolution.shinka_novelty_ucb1)
  4. NativeWalMotifMiner (fractalpus.smartscripts.native_wal_motif_miner)
  5. PromptRetirementAuditor (fractalpus.rsi.retire)

Emits tamper-evident DecisionContractV1 / DecisionEffectV1 receipts with
canonical SHA-256 digests and exact before/after artifact comparisons.
Strictly fail-open per organ and guarantees zero filesystem writes under
``ops_dir`` when ``dry_run=True``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

try:
    from fractalpus.effective_work import (
        DECISION_CONTRACT_SCHEMA,
        DECISION_EFFECT_SCHEMA,
    )
except ImportError:  # pragma: no cover - isolated fallback
    DECISION_CONTRACT_SCHEMA = "DecisionContractV1"
    DECISION_EFFECT_SCHEMA = "DecisionEffectV1"

try:
    from fractalpus.octopus_ledger.emitter import record_organ_activation
except ImportError:  # pragma: no cover - isolated fallback
    record_organ_activation = None  # type: ignore[assignment]

try:
    from fractalpus.epistemic_calibration.verifier_brier_engine import (
        build_decision_envelope as _brier_build_decision_envelope,
        load_predictions as _brier_load_predictions,
        recalibrate_verifiers as _brier_recalibrate_verifiers,
        score_all_verifiers as _brier_score_all_verifiers,
    )

    _BRIER_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated fallback
    _brier_build_decision_envelope = None  # type: ignore[assignment]
    _brier_load_predictions = None  # type: ignore[assignment]
    _brier_recalibrate_verifiers = None  # type: ignore[assignment]
    _brier_score_all_verifiers = None  # type: ignore[assignment]
    _BRIER_AVAILABLE = False

try:
    from fractalpus.immune.negative_ledger_antibodies import (
        compile_antibodies as _antibody_compile,
        load_antibodies as _antibody_load,
        mine_negative_ledger as _antibody_mine,
        save_antibodies as _antibody_save,
    )

    _ANTIBODY_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated fallback
    _antibody_compile = None  # type: ignore[assignment]
    _antibody_load = None  # type: ignore[assignment]
    _antibody_mine = None  # type: ignore[assignment]
    _antibody_save = None  # type: ignore[assignment]
    _ANTIBODY_AVAILABLE = False

try:
    from fractalpus.evolution.shinka_novelty_ucb1 import (
        DEFAULT_MUTATION_OPERATORS as _SHINKA_DEFAULT_OPERATORS,
        ShinkaNoveltyFilter as _ShinkaNoveltyFilter,
        UCB1OperatorBandit as _UCB1OperatorBandit,
        extract_e_value_delta as _shinka_extract_e_value_delta,
    )

    _SHINKA_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated fallback
    _SHINKA_DEFAULT_OPERATORS = ()
    _ShinkaNoveltyFilter = None  # type: ignore[assignment]
    _UCB1OperatorBandit = None  # type: ignore[assignment]
    _shinka_extract_e_value_delta = None  # type: ignore[assignment]
    _SHINKA_AVAILABLE = False

try:
    from fractalpus.smartscripts.native_wal_motif_miner import (
        build_decision_receipts as _wal_build_decision_receipts,
        build_roi_report as _wal_build_roi_report,
        load_wal_events as _wal_load_events,
        mine_wal_motifs as _wal_mine_motifs,
    )

    _WAL_MINER_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated fallback
    _wal_build_decision_receipts = None  # type: ignore[assignment]
    _wal_build_roi_report = None  # type: ignore[assignment]
    _wal_load_events = None  # type: ignore[assignment]
    _wal_mine_motifs = None  # type: ignore[assignment]
    _WAL_MINER_AVAILABLE = False

try:
    from fractalpus.rsi.retire import audit_retirements as _rsi_audit_retirements

    _RETIRE_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated fallback
    _rsi_audit_retirements = None  # type: ignore[assignment]
    _RETIRE_AVAILABLE = False

try:
    from fractalpus.rsi._io import suppress_rsi_telemetry as _suppress_rsi_telemetry
except ImportError:  # pragma: no cover - isolated fallback
    _suppress_rsi_telemetry = None  # type: ignore[assignment]

try:
    from fractalpus.storage_io import (
        file_lock as _storage_file_lock,
        locked_append_jsonl as _locked_append_jsonl,
    )
except ImportError:  # pragma: no cover - isolated fallback
    _storage_file_lock = None  # type: ignore[assignment]
    _locked_append_jsonl = None  # type: ignore[assignment]


POST_WAVE_ORGAN_IDS: tuple[str, ...] = (
    "VerifierBrierEngine",
    "NegativeLedgerAntibodies",
    "ShinkaNoveltyUCB1",
    "NativeWalMotifMiner",
    "PromptRetirementAuditor",
)

_PIPELINE_PRODUCER_ID = "fractalpus.consolidation.post_wave_organ_autowirer"
_PIPELINE_CONSUMER_ID = "fractalpus.consolidation.sleep_engine"
_ORGAN_CONSUMER_IDS: dict[str, str] = {
    "VerifierBrierEngine": "merge_quorum_gate",
    "NegativeLedgerAntibodies": "fractalpus.bus.dispatch",
    "ShinkaNoveltyUCB1": "fractalpus.evolution.mutation_scheduler",
    "NativeWalMotifMiner": "fractalpus.smartscripts.compiler",
    "PromptRetirementAuditor": "fractalpus.rsi.adapter_closeout_consumer",
}
_ORGAN_ACTIVATION_MECHANISMS: dict[str, str] = {
    "VerifierBrierEngine": "post_wave_autowirer:verifier_brier_engine",
    "NegativeLedgerAntibodies": "post_wave_autowirer:negative_ledger_antibodies",
    "ShinkaNoveltyUCB1": "post_wave_autowirer:shinka_novelty_ucb1",
    "NativeWalMotifMiner": "post_wave_autowirer:native_wal_motif_miner",
    "PromptRetirementAuditor": "post_wave_autowirer:prompt_retirement_auditor",
}
_REPORT_SCHEMA_VERSION = "PostWaveConsolidationReportV1"
_CONSOLIDATION_SUBDIR = "consolidation"
_RECEIPTS_FILENAME = "post_wave_autowire_receipts.jsonl"

_HEX_DIGEST_CHARS: frozenset[str] = frozenset("0123456789abcdef")

__all__ = [
    "POST_WAVE_ORGAN_IDS",
    "OrganRunReceipt",
    "PostWaveConsolidationReport",
    "run_post_wave_consolidation_pipeline",
    "verify_receipt_integrity",
    "format_post_wave_summary",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _HEX_DIGEST_CHARS for ch in value)
    )


def _file_canonical_sha256(path: Path) -> str:
    """Return canonical JSON SHA-256 for existing JSON files, raw SHA-256 otherwise."""
    if not path.is_file():
        return "absent"
    raw = path.read_bytes()
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return _sha256_bytes(raw)
    return _sha256_canonical(parsed)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write canonical UTF-8 JSON via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl_fail_open(path: Path, record: Mapping[str, Any]) -> bool:
    """Append a single JSONL record without raising on IO errors."""
    try:
        if _locked_append_jsonl is not None:
            _locked_append_jsonl(path, dict(record))
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        line = _canonical_json(dict(record)) + "\n"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except Exception:
        return False


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_jsonl_records(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read dict rows from JSONL, counting malformed or non-dict lines."""
    if not path.is_file():
        return [], 0
    records: list[dict[str, Any]] = []
    malformed = 0
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for raw_line in fh:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                malformed += 1
                continue
            if not isinstance(parsed, dict):
                malformed += 1
                continue
            records.append(parsed)
    return records, malformed


def _build_contract_and_effect(
    *,
    producer_id: str,
    consumer_id: str,
    activation_mechanism: str,
    changed: bool,
    before: str,
    after: str,
    receipt_id: str,
    provenance: str,
    claimed_state: str,
    crash_count: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": producer_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": producer_id,
        "claimed_state": claimed_state,
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    return contract, effect


@dataclass(frozen=True)
class OrganRunReceipt:
    """Tamper-evident execution receipt for one post-wave organ adapter."""

    organ_id: str
    receipt_id: str
    timestamp_utc: str
    status: str
    invoked: bool
    changed: bool
    claimed_state: str
    provenance: str
    dry_run: bool
    crash_count: int
    inputs_seen: int
    malformed_count: int
    outputs_written: tuple[str, ...]
    artifact_path: str | None
    before_sha256: str
    after_sha256: str
    latency_ms: float
    error: str | None
    summary: dict[str, Any] = field(default_factory=dict)
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)
    receipt_sha256: str = ""

    def _body_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "status": self.status,
            "invoked": self.invoked,
            "changed": self.changed,
            "claimed_state": self.claimed_state,
            "provenance": self.provenance,
            "dry_run": self.dry_run,
            "crash_count": self.crash_count,
            "inputs_seen": self.inputs_seen,
            "malformed_count": self.malformed_count,
            "outputs_written": list(self.outputs_written),
            "artifact_path": self.artifact_path,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "summary": dict(self.summary),
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }

    def to_dict(self) -> dict[str, Any]:
        body = self._body_dict()
        body["receipt_sha256"] = self.receipt_sha256 or _sha256_canonical(body)
        return body


@dataclass(frozen=True)
class PostWaveConsolidationReport:
    """Aggregate tamper-evident report for a post-wave autowirer run."""

    schema_version: str
    run_id: str
    timestamp_utc: str
    ops_dir: str
    repo_root: str | None
    dry_run: bool
    provenance: str
    organs_requested: tuple[str, ...]
    organs_executed: tuple[str, ...]
    organs_effective: tuple[str, ...]
    organs_errored: tuple[str, ...]
    organs_skipped: tuple[str, ...]
    changed: bool
    claimed_state: str
    crash_count: int
    receipts: tuple[OrganRunReceipt, ...]
    receipts_ledger_path: str | None
    ledger_emitted: bool
    latency_ms: float
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)
    receipt_sha256: str = ""

    def _body_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "timestamp_utc": self.timestamp_utc,
            "ops_dir": self.ops_dir,
            "repo_root": self.repo_root,
            "dry_run": self.dry_run,
            "provenance": self.provenance,
            "organs_requested": list(self.organs_requested),
            "organs_executed": list(self.organs_executed),
            "organs_effective": list(self.organs_effective),
            "organs_errored": list(self.organs_errored),
            "organs_skipped": list(self.organs_skipped),
            "changed": self.changed,
            "claimed_state": self.claimed_state,
            "crash_count": self.crash_count,
            "receipts": [r.to_dict() for r in self.receipts],
            "receipts_ledger_path": self.receipts_ledger_path,
            "ledger_emitted": self.ledger_emitted,
            "latency_ms": self.latency_ms,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }

    def to_dict(self) -> dict[str, Any]:
        body = self._body_dict()
        body["receipt_sha256"] = self.receipt_sha256 or _sha256_canonical(body)
        return body


def _seal_organ_receipt(
    *,
    organ_id: str,
    status: str,
    invoked: bool,
    changed: bool,
    provenance: str,
    dry_run: bool,
    crash_count: int,
    inputs_seen: int,
    malformed_count: int,
    outputs_written: Sequence[str],
    artifact_path: str | None,
    before_sha256: str,
    after_sha256: str,
    latency_ms: float,
    error: str | None,
    summary: Mapping[str, Any],
    decision_contract: Mapping[str, Any] | None = None,
    decision_effect: Mapping[str, Any] | None = None,
    receipt_id: str | None = None,
) -> OrganRunReceipt:
    eff_changed = bool(changed and not dry_run and crash_count == 0)
    if not invoked:
        claimed_state = "AVAILABLE"
    elif eff_changed:
        claimed_state = "EFFECTIVE"
    else:
        claimed_state = "INVOKED"

    eff_receipt_id = receipt_id or f"pw-{organ_id.lower()}-{uuid.uuid4().hex[:12]}"
    ts_utc = _utc_now_iso()

    if decision_contract is not None and decision_effect is not None:
        contract = dict(decision_contract)
        effect = dict(decision_effect)
        contract["schema_version"] = DECISION_CONTRACT_SCHEMA
        contract["producer_id"] = organ_id
        contract["default_on"] = True
        effect["schema_version"] = DECISION_EFFECT_SCHEMA
        effect["producer_id"] = organ_id
        effect["claimed_state"] = claimed_state
        effect["provenance"] = provenance
        effect["crash_count"] = int(crash_count)
        effect["behavioral_delta"] = {
            "changed": eff_changed,
            "before": str(before_sha256),
            "after": str(after_sha256),
            "receipt_id": eff_receipt_id,
        }
    else:
        contract, effect = _build_contract_and_effect(
            producer_id=organ_id,
            consumer_id=_ORGAN_CONSUMER_IDS.get(organ_id, _PIPELINE_CONSUMER_ID),
            activation_mechanism=_ORGAN_ACTIVATION_MECHANISMS.get(
                organ_id, f"post_wave_autowirer:{organ_id}"
            ),
            changed=eff_changed,
            before=before_sha256,
            after=after_sha256,
            receipt_id=eff_receipt_id,
            provenance=provenance,
            claimed_state=claimed_state,
            crash_count=crash_count,
        )

    draft = OrganRunReceipt(
        organ_id=organ_id,
        receipt_id=eff_receipt_id,
        timestamp_utc=ts_utc,
        status=status,
        invoked=invoked,
        changed=eff_changed,
        claimed_state=claimed_state,
        provenance=provenance,
        dry_run=dry_run,
        crash_count=int(crash_count),
        inputs_seen=int(inputs_seen),
        malformed_count=int(malformed_count),
        outputs_written=tuple(outputs_written),
        artifact_path=artifact_path,
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        latency_ms=round(float(latency_ms), 3),
        error=error,
        summary=dict(summary),
        decision_contract=contract,
        decision_effect=effect,
    )
    digest = _sha256_canonical(draft._body_dict())
    return replace(draft, receipt_sha256=digest)


def _emit_organ_ledger_fail_open(
    *,
    ops_dir: Path,
    organ_id: str,
    phase: str,
    invoked: bool,
    effective: bool,
    provenance: str,
    latency_ms: float,
    decision_contract: Mapping[str, Any],
    decision_effect: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> bool:
    if record_organ_activation is None:
        return False
    try:
        emitted = record_organ_activation(
            organ_id,
            phase=phase,
            invoked=invoked,
            effective=effective,
            latency_ms=latency_ms,
            provenance=provenance,
            decision_contract=dict(decision_contract),
            decision_effect=dict(decision_effect),
            detail=dict(detail),
            ops_dir=ops_dir,
        )
        return emitted is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Organ 1: VerifierBrierEngine
# ---------------------------------------------------------------------------


def _run_verifier_brier_engine(
    ops_dir: Path,
    consolidation_dir: Path,
    *,
    dry_run: bool,
    provenance: str,
) -> OrganRunReceipt:
    organ_id = "VerifierBrierEngine"
    t0 = time.perf_counter()
    input_path = ops_dir / "verifier_predictions.jsonl"
    artifact_path = consolidation_dir / "verifier_brier_summary.json"
    before_sha = _file_canonical_sha256(artifact_path)

    if not _BRIER_AVAILABLE:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="unavailable",
            invoked=False,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error="module_unavailable",
            summary={"input_path": str(input_path), "available": False},
        )

    try:
        predictions, quarantined = _brier_load_predictions(input_path)
        malformed_count = len(quarantined)
        inputs_seen = len(predictions)

        if inputs_seen == 0:
            status = "no_inputs" if not input_path.is_file() else "empty_inputs"
            return _seal_organ_receipt(
                organ_id=organ_id,
                status=status,
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=malformed_count,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "input_path": str(input_path),
                    "input_exists": input_path.is_file(),
                    "prediction_count": 0,
                    "quarantined_count": malformed_count,
                },
            )

        # Always pass ops_dir=None here so dry_run never writes and live emission
        # is performed exactly once by the autowirer.
        scored = _brier_score_all_verifiers(
            predictions,
            ops_dir=None,
            provenance=provenance,
        )
        recal = _brier_recalibrate_verifiers(
            predictions,
            method="all",
            ops_dir=None,
            provenance=provenance,
        )

        # Exclude volatile UUID receipt_ids from the persisted summary so
        # identical inputs yield identical canonical SHA-256 across runs.
        payload: dict[str, Any] = {
            "organ_id": organ_id,
            "schema_version": "VerifierBrierSummaryV1",
            "input_file": "verifier_predictions.jsonl",
            "total_records": scored["total_records"],
            "scored_records": scored["scored_records"],
            "quarantined_count": malformed_count,
            "reports": scored["reports"],
            "quorum_weights": scored["quorum_weights"],
            "normalized_weights": scored["normalized_weights"],
            "recalibration": {
                "method": recal["method"],
                "verifiers": recal["verifiers"],
                "quorum_weights": recal["quorum_weights"],
                "normalized_weights": recal["normalized_weights"],
                "total_records": recal["total_records"],
                "scored_records": recal["scored_records"],
            },
        }
        candidate_sha = _sha256_canonical(payload)
        outputs_written: list[str] = []
        changed = False
        after_sha = before_sha

        if not dry_run:
            if candidate_sha != before_sha:
                _atomic_write_json(artifact_path, payload)
                outputs_written.append(str(artifact_path))
                after_sha = _file_canonical_sha256(artifact_path)
                changed = after_sha != before_sha
            else:
                after_sha = before_sha

        receipt_id = f"pw-brier-{candidate_sha[:12]}"
        contract, effect = _brier_build_decision_envelope(
            organ_id,
            _ORGAN_CONSUMER_IDS[organ_id],
            _ORGAN_ACTIVATION_MECHANISMS[organ_id],
            before=before_sha,
            after=after_sha,
            receipt_id=receipt_id,
            provenance=provenance,
            effective=changed,
        )
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="ok",
            invoked=True,
            changed=changed,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=inputs_seen,
            malformed_count=malformed_count,
            outputs_written=outputs_written,
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=None,
            summary={
                "input_path": str(input_path),
                "verifier_count": len(scored["reports"]),
                "scored_records": scored["scored_records"],
                "quarantined_count": malformed_count,
                "candidate_sha256": candidate_sha,
            },
            decision_contract=contract,
            decision_effect=effect,
            receipt_id=receipt_id,
        )
    except Exception as exc:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="error",
            invoked=True,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=1,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{type(exc).__name__}: {exc}",
            summary={"input_path": str(input_path)},
        )


# ---------------------------------------------------------------------------
# Organ 2: NegativeLedgerAntibodies
# ---------------------------------------------------------------------------

# Strip volatile timestamps filled by negative_ledger_antibodies when entries
# omit created_at/updated_at so repeated runs on identical inputs are idempotent.
_VOLATILE_ANTIBODY_KEYS: frozenset[str] = frozenset({"created_at", "updated_at"})


def _strip_volatile_keys(obj: Any, volatile_keys: frozenset[str]) -> Any:
    if isinstance(obj, Mapping):
        return {
            k: _strip_volatile_keys(v, volatile_keys)
            for k, v in obj.items()
            if k not in volatile_keys
        }
    if isinstance(obj, list):
        return [_strip_volatile_keys(item, volatile_keys) for item in obj]
    return obj


def _antibody_semantic_sha256(items: Sequence[Mapping[str, Any]]) -> str:
    return _sha256_canonical(_strip_volatile_keys(list(items), _VOLATILE_ANTIBODY_KEYS))


def _antibody_file_semantic_sha256(path: Path) -> str:
    if not path.is_file():
        return "absent"
    raw = path.read_bytes()
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return _sha256_bytes(raw)
    if isinstance(parsed, list):
        return _antibody_semantic_sha256(parsed)
    return _sha256_canonical(_strip_volatile_keys(parsed, _VOLATILE_ANTIBODY_KEYS))


def _run_negative_ledger_antibodies(
    ops_dir: Path,
    consolidation_dir: Path,
    *,
    dry_run: bool,
    provenance: str,
) -> OrganRunReceipt:
    organ_id = "NegativeLedgerAntibodies"
    t0 = time.perf_counter()
    graveyard_path = ops_dir / "graveyard.jsonl"
    neg_ledger_path = ops_dir / "negative_ledger.jsonl"
    artifact_path = consolidation_dir / "compiled_antibodies.json"
    before_sha = _antibody_file_semantic_sha256(artifact_path)

    if not _ANTIBODY_AVAILABLE:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="unavailable",
            invoked=False,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error="module_unavailable",
            summary={"available": False},
        )

    try:
        entries, skipped = _antibody_mine(
            graveyard_path=graveyard_path if graveyard_path.is_file() else None,
            negative_ledger_path=neg_ledger_path if neg_ledger_path.is_file() else None,
        )
        existing_antibodies, existing_skipped = _antibody_load(artifact_path)
        malformed_count = skipped + existing_skipped
        inputs_seen = len(entries)

        any_input = graveyard_path.is_file() or neg_ledger_path.is_file()
        if inputs_seen == 0 and not (any_input and existing_antibodies):
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="empty_inputs" if any_input else "no_inputs",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=malformed_count,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "graveyard_exists": graveyard_path.is_file(),
                    "negative_ledger_exists": neg_ledger_path.is_file(),
                    "existing_antibody_count": len(existing_antibodies),
                    "compiled_count": 0,
                    "skipped_malformed": malformed_count,
                },
            )

        compiled = _antibody_compile(entries)
        serialized = [ab.to_dict() for ab in compiled]
        candidate_sha = _antibody_semantic_sha256(serialized)
        outputs_written: list[str] = []
        changed = False
        after_sha = before_sha

        if not dry_run:
            if candidate_sha != before_sha:
                _antibody_save(compiled, artifact_path)
                outputs_written.append(str(artifact_path))
                after_sha = _antibody_file_semantic_sha256(artifact_path)
                changed = after_sha != before_sha
            else:
                after_sha = before_sha

        receipt_id = f"pw-antibody-{candidate_sha[:12]}"
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="ok",
            invoked=True,
            changed=changed,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=inputs_seen,
            malformed_count=malformed_count,
            outputs_written=outputs_written,
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=None,
            summary={
                "entries_mined": inputs_seen,
                "existing_antibody_count": len(existing_antibodies),
                "compiled_count": len(compiled),
                "block_count": sum(1 for ab in compiled if ab.severity == "block"),
                "skipped_malformed": malformed_count,
                "candidate_sha256": candidate_sha,
            },
            receipt_id=receipt_id,
        )
    except Exception as exc:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="error",
            invoked=True,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=1,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{type(exc).__name__}: {exc}",
            summary={
                "graveyard_path": str(graveyard_path),
                "negative_ledger_path": str(neg_ledger_path),
            },
        )


# ---------------------------------------------------------------------------
# Organ 3: ShinkaNoveltyUCB1
# ---------------------------------------------------------------------------


def _extract_operator_name(record: Mapping[str, Any]) -> str | None:
    for key in (
        "mutation_operator",
        "operator",
        "selected_operator",
        "operator_name",
        "mutation_op",
    ):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_candidate_source(
    record: Mapping[str, Any], *, allow_source_key: bool = False
) -> str | None:
    keys = (
        ("source", "code", "diff", "patch", "candidate_source", "content")
        if allow_source_key
        else ("code", "diff", "patch", "candidate_source", "content")
    )
    for key in keys:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _run_shinka_novelty_ucb1(
    ops_dir: Path,
    consolidation_dir: Path,
    *,
    dry_run: bool,
    provenance: str,
) -> OrganRunReceipt:
    organ_id = "ShinkaNoveltyUCB1"
    t0 = time.perf_counter()
    artifact_path = consolidation_dir / "shinka_ucb1_state.json"
    before_sha = _file_canonical_sha256(artifact_path)

    outcome_sources = (
        ops_dir / "arena_trajectory.jsonl",
        ops_dir / "routing_ledger.jsonl",
        ops_dir / "tier_outcomes.jsonl",
        ops_dir / "shinka_candidates.jsonl",
    )

    if not _SHINKA_AVAILABLE:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="unavailable",
            invoked=False,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error="module_unavailable",
            summary={"available": False},
        )

    try:
        lock_ctx = (
            _storage_file_lock(artifact_path.with_suffix(artifact_path.suffix + ".lock"))
            if (not dry_run and _storage_file_lock is not None)
            else nullcontext()
        )
        with lock_ctx:
            before_sha = _file_canonical_sha256(artifact_path)
            existing_state = _read_json_dict(artifact_path) or {}
            history: list[dict[str, Any]] = []
            seen_outcome_keys: set[str] = set()
            seen_outcome_ids: set[str] = set()
            seen_candidate_keys: set[str] = set()
            seen_candidate_ids: set[str] = set()
            archive_records: list[dict[str, Any]] = []
            operators: list[str] = list(_SHINKA_DEFAULT_OPERATORS)

            def _ensure_operator(op_name: str) -> None:
                if op_name and op_name not in operators:
                    operators.append(op_name)

            for raw_item in existing_state.get("history") or ():
                if not isinstance(raw_item, Mapping):
                    continue
                op_val = raw_item.get("operator")
                rew_val = raw_item.get("reward")
                if (
                    isinstance(op_val, str)
                    and op_val.strip()
                    and not isinstance(rew_val, bool)
                    and isinstance(rew_val, (int, float))
                    and math.isfinite(float(rew_val))
                ):
                    clean_op = op_val.strip()
                    ekey = str(raw_item.get("event_key") or "").strip()
                    rid = str(raw_item.get("record_id") or "").strip()
                    _ensure_operator(clean_op)
                    entry: dict[str, Any] = {
                        "event_key": ekey,
                        "operator": clean_op,
                        "reward": float(rew_val),
                    }
                    if rid:
                        entry["record_id"] = rid
                        seen_outcome_ids.add(rid)
                    history.append(entry)
                    if ekey:
                        seen_outcome_keys.add(ekey)

            for raw_cand in existing_state.get("novelty_archive") or ():
                if not isinstance(raw_cand, Mapping):
                    continue
                cid = str(raw_cand.get("candidate_id") or "").strip()
                src = raw_cand.get("source")
                if cid and isinstance(src, str) and src.strip():
                    rec = {
                        "candidate_id": cid,
                        "source": src,
                        "wl_signature": str(raw_cand.get("wl_signature") or ""),
                        "accepted": bool(raw_cand.get("accepted", True)),
                        "similarity": float(raw_cand.get("similarity", 0.0)),
                        "reason": str(raw_cand.get("reason") or ""),
                        "event_key": str(raw_cand.get("event_key") or ""),
                    }
                    rid = str(raw_cand.get("record_id") or "").strip()
                    if rid:
                        rec["record_id"] = rid
                        seen_candidate_ids.add(rid)
                    archive_records.append(rec)
                    if rec["event_key"]:
                        seen_candidate_keys.add(rec["event_key"])

            malformed_count = 0
            raw_records_scanned = 0
            pending_outcomes: list[tuple[str, str | None, str, float]] = []
            pending_candidates: list[tuple[str, str | None, str, str]] = []
            batch_outcome_keys: set[str] = set()
            batch_outcome_ids: set[str] = set()
            batch_candidate_keys: set[str] = set()
            batch_candidate_ids: set[str] = set()
            any_source_exists = False

            for src_path in outcome_sources:
                if not src_path.is_file():
                    continue
                any_source_exists = True
                rows, bad = _read_jsonl_records(src_path)
                malformed_count += bad
                raw_records_scanned += len(rows)

                for idx, rec in enumerate(rows):
                    row_digest = _sha256_canonical(rec)[:16]
                    raw_explicit_id = rec.get("receipt_id") or rec.get("id")
                    explicit_id_str = (
                        str(raw_explicit_id).strip()
                        if raw_explicit_id is not None and str(raw_explicit_id).strip()
                        else ""
                    )
                    explicit_key = (
                        f"{src_path.name}:id:{explicit_id_str}"
                        if explicit_id_str
                        else None
                    )
                    event_key = f"{src_path.name}:{explicit_id_str or idx}:{row_digest}"

                    op_name = _extract_operator_name(rec)
                    if (
                        op_name is not None
                        and event_key not in seen_outcome_keys
                        and event_key not in batch_outcome_keys
                        and (
                            explicit_key is None
                            or (
                                explicit_key not in seen_outcome_ids
                                and explicit_key not in batch_outcome_ids
                            )
                        )
                    ):
                        try:
                            reward = _shinka_extract_e_value_delta(rec)
                        except (ValueError, TypeError):
                            reward = None
                        if reward is not None and math.isfinite(reward):
                            _ensure_operator(op_name)
                            pending_outcomes.append(
                                (event_key, explicit_key, op_name, float(reward))
                            )
                            batch_outcome_keys.add(event_key)
                            if explicit_key is not None:
                                batch_outcome_ids.add(explicit_key)

                    cand_src = _extract_candidate_source(
                        rec,
                        allow_source_key=(src_path.name == "shinka_candidates.jsonl"),
                    )
                    if (
                        cand_src is not None
                        and event_key not in seen_candidate_keys
                        and event_key not in batch_candidate_keys
                        and (
                            explicit_key is None
                            or (
                                explicit_key not in seen_candidate_ids
                                and explicit_key not in batch_candidate_ids
                            )
                        )
                    ):
                        cid = str(
                            rec.get("candidate_id")
                            or rec.get("id")
                            or f"{src_path.stem}-{idx}-{row_digest[:8]}"
                        ).strip()
                        pending_candidates.append(
                            (event_key, explicit_key, cid, cand_src)
                        )
                        batch_candidate_keys.add(event_key)
                        if explicit_key is not None:
                            batch_candidate_ids.add(explicit_key)

            bandit = _UCB1OperatorBandit(operators=tuple(operators))
            for item in history:
                bandit.record_outcome(item["operator"], item["reward"])

            new_outcomes_count = 0
            for event_key, explicit_key, op_name, reward in pending_outcomes:
                realized = bandit.record_outcome(op_name, reward)
                entry = {
                    "event_key": event_key,
                    "operator": op_name,
                    "reward": float(realized),
                }
                if explicit_key is not None:
                    entry["record_id"] = explicit_key
                    seen_outcome_ids.add(explicit_key)
                history.append(entry)
                seen_outcome_keys.add(event_key)
                new_outcomes_count += 1

            novelty = _ShinkaNoveltyFilter(auto_archive=True)
            for item in archive_records:
                if item.get("accepted", True):
                    novelty.register(item["candidate_id"], item["source"])

            new_candidates_count = 0
            new_accepted_count = 0
            new_rejected_count = 0
            for event_key, explicit_key, cid, cand_src in pending_candidates:
                decision = novelty.evaluate(cand_src, candidate_id=cid, record=True)
                cand_entry: dict[str, Any] = {
                    "event_key": event_key,
                    "candidate_id": cid,
                    "source": cand_src,
                    "wl_signature": decision.wl_signature,
                    "accepted": decision.accepted,
                    "similarity": round(float(decision.similarity), 6),
                    "reason": decision.reason,
                }
                if explicit_key is not None:
                    cand_entry["record_id"] = explicit_key
                    seen_candidate_ids.add(explicit_key)
                archive_records.append(cand_entry)
                seen_candidate_keys.add(event_key)
                new_candidates_count += 1
                if decision.accepted:
                    new_accepted_count += 1
                else:
                    new_rejected_count += 1

            observations_processed = new_outcomes_count + new_candidates_count
            inputs_seen = raw_records_scanned

            if observations_processed == 0 and not history and not archive_records:
                return _seal_organ_receipt(
                    organ_id=organ_id,
                    status="empty_inputs" if any_source_exists else "no_inputs",
                    invoked=True,
                    changed=False,
                    provenance=provenance,
                    dry_run=dry_run,
                    crash_count=0,
                    inputs_seen=inputs_seen,
                    malformed_count=malformed_count,
                    outputs_written=(),
                    artifact_path=str(artifact_path),
                    before_sha256=before_sha,
                    after_sha256=before_sha,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    error=None,
                    summary={
                        "records_scanned": raw_records_scanned,
                        "new_outcomes": 0,
                        "new_candidates": 0,
                        "malformed_count": malformed_count,
                        "recommended_operator": bandit.select_operator(),
                    },
                )

            # Strip wall-clock timing fields from persisted telemetry so repeated runs
            # on identical inputs produce identical canonical SHA-256 digests.
            raw_telemetry = novelty.telemetry()
            det_telemetry = {
                k: v for k, v in raw_telemetry.items() if k != "avg_latency_ms"
            }
            payload: dict[str, Any] = {
                "organ_id": organ_id,
                "schema_version": "ShinkaUCB1StateV1",
                "operators": list(operators),
                "recommended_operator": bandit.select_operator(),
                "history": history,
                "bandit_summary": bandit.summary(),
                "novelty_archive": archive_records,
                "novelty_telemetry": det_telemetry,
            }
            candidate_sha = _sha256_canonical(payload)
            outputs_written: list[str] = []
            changed = False
            after_sha = before_sha

            if not dry_run and observations_processed > 0:
                if candidate_sha != before_sha:
                    _atomic_write_json(artifact_path, payload)
                    outputs_written.append(str(artifact_path))
                    after_sha = _file_canonical_sha256(artifact_path)
                    changed = after_sha != before_sha
                else:
                    after_sha = before_sha

        receipt_id = f"pw-shinka-{candidate_sha[:12]}"
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="ok",
            invoked=True,
            changed=changed,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=inputs_seen,
            malformed_count=malformed_count,
            outputs_written=outputs_written,
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=None,
            summary={
                "records_scanned": raw_records_scanned,
                "new_outcomes": new_outcomes_count,
                "total_outcomes": len(history),
                "new_candidates": new_candidates_count,
                "new_accepted": new_accepted_count,
                "new_rejected": new_rejected_count,
                "recommended_operator": payload["recommended_operator"],
                "candidate_sha256": candidate_sha,
            },
            receipt_id=receipt_id,
        )
    except Exception as exc:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="error",
            invoked=True,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=1,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{type(exc).__name__}: {exc}",
            summary={"state_path": str(artifact_path)},
        )


# ---------------------------------------------------------------------------
# Organ 4: NativeWalMotifMiner
# ---------------------------------------------------------------------------


def _run_native_wal_motif_miner(
    ops_dir: Path,
    consolidation_dir: Path,
    *,
    dry_run: bool,
    provenance: str,
) -> OrganRunReceipt:
    organ_id = "NativeWalMotifMiner"
    t0 = time.perf_counter()
    primary_wal = ops_dir / "wal" / "post_tool_use.jsonl"
    fallback_wal = ops_dir / "trajectories.wal.jsonl"
    wal_path = primary_wal if primary_wal.is_file() else fallback_wal
    artifact_path = consolidation_dir / "wal_motifs_summary.json"
    before_sha = _file_canonical_sha256(artifact_path)

    if not _WAL_MINER_AVAILABLE:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="unavailable",
            invoked=False,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error="module_unavailable",
            summary={"wal_path": str(wal_path), "available": False},
        )

    try:
        if not wal_path.is_file():
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="no_inputs",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=0,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "primary_wal_exists": False,
                    "fallback_wal_exists": False,
                    "events_loaded": 0,
                },
            )

        events, load_stats = _wal_load_events(wal_path)
        inputs_seen = len(events)
        malformed_count = int(load_stats.get("malformed_lines", 0))

        if inputs_seen == 0:
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="empty_inputs",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=malformed_count,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "wal_path": str(wal_path),
                    "events_loaded": 0,
                    "malformed_lines": malformed_count,
                },
            )

        # Pass emit_receipt=False & ops_dir=None so dry_run writes nothing and
        # the autowirer controls ledger emission cleanly.
        mined = _wal_mine_motifs(
            wal_path,
            ops_dir=None,
            emit_receipt=False,
            provenance=provenance,
        )
        roi = _wal_build_roi_report(
            wal_path=wal_path,
            ops_dir=None,
            emit_receipt=False,
            provenance=provenance,
        )

        admitted_count = int(mined.get("admitted_count", 0))
        total_savings = (
            float(mined.get("total_tokens_saved", 0) or 0)
            + float(mined.get("total_latency_saved_ms", 0) or 0)
            + float(mined.get("total_usd_saved", 0) or 0)
        )
        if admitted_count == 0 and total_savings <= 0.0:
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="no_motifs",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=inputs_seen,
                malformed_count=malformed_count,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "wal_path": str(wal_path),
                    "events_loaded": inputs_seen,
                    "malformed_lines": malformed_count,
                    "motifs_total": int(mined.get("motifs_total", 0)),
                    "admitted_count": 0,
                    "rejected_count": int(mined.get("rejected_count", 0)),
                },
            )

        # Exclude volatile timing & ledger metadata so repeated runs on identical
        # WAL contents produce identical canonical SHA-256 digests.
        payload: dict[str, Any] = {
            "organ_id": organ_id,
            "schema_version": "WalMotifsSummaryV1",
            "wal_file": wal_path.relative_to(ops_dir).as_posix()
            if wal_path.is_relative_to(ops_dir)
            else wal_path.name,
            "events_loaded": mined["events_loaded"],
            "malformed_lines": mined["malformed_lines"],
            "sessions_count": mined["sessions_count"],
            "motifs_total": mined["motifs_total"],
            "admitted_count": mined["admitted_count"],
            "rejected_count": mined["rejected_count"],
            "motifs": mined["motifs"],
            "total_tokens_saved": mined["total_tokens_saved"],
            "total_latency_saved_ms": mined["total_latency_saved_ms"],
            "total_usd_saved": mined["total_usd_saved"],
            "pricing_basis": mined["pricing_basis"],
            "roi": {
                "projected_tokens_saved": roi["projected_tokens_saved"],
                "projected_latency_saved_ms": roi["projected_latency_saved_ms"],
                "projected_usd_saved": roi["projected_usd_saved"],
                "realized_tokens_saved": roi["realized_tokens_saved"],
                "realized_latency_saved_ms": roi["realized_latency_saved_ms"],
                "realized_usd_saved": roi["realized_usd_saved"],
                "total_tokens_saved": roi["total_tokens_saved"],
                "total_latency_saved_ms": roi["total_latency_saved_ms"],
                "total_usd_saved": roi["total_usd_saved"],
            },
        }
        candidate_sha = _sha256_canonical(payload)
        outputs_written: list[str] = []
        changed = False
        after_sha = before_sha

        if not dry_run:
            if candidate_sha != before_sha:
                _atomic_write_json(artifact_path, payload)
                outputs_written.append(str(artifact_path))
                after_sha = _file_canonical_sha256(artifact_path)
                changed = after_sha != before_sha
            else:
                after_sha = before_sha

        receipt_id = f"pw-wal-{candidate_sha[:12]}"
        built = _wal_build_decision_receipts(
            action="post_wave_wal_motif_mining",
            receipt_id=receipt_id,
            before=before_sha,
            after=after_sha,
            changed=changed,
            ops_dir=None,
            tokens_saved_est=mined["total_tokens_saved"],
            cost_usd_saved=mined["total_usd_saved"],
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            provenance=provenance,
        )
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="ok",
            invoked=True,
            changed=changed,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=inputs_seen,
            malformed_count=malformed_count,
            outputs_written=outputs_written,
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=None,
            summary={
                "wal_path": str(wal_path),
                "events_loaded": inputs_seen,
                "malformed_lines": malformed_count,
                "motifs_total": mined["motifs_total"],
                "admitted_count": mined["admitted_count"],
                "rejected_count": mined["rejected_count"],
                "candidate_sha256": candidate_sha,
            },
            decision_contract=built["decision_contract"],
            decision_effect=built["decision_effect"],
            receipt_id=receipt_id,
        )
    except Exception as exc:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="error",
            invoked=True,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=1,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{type(exc).__name__}: {exc}",
            summary={"wal_path": str(wal_path)},
        )


# ---------------------------------------------------------------------------
# Organ 5: PromptRetirementAuditor
# ---------------------------------------------------------------------------


def _run_prompt_retirement_auditor(
    ops_dir: Path,
    consolidation_dir: Path,
    *,
    repo_root: Path,
    dry_run: bool,
    provenance: str,
) -> OrganRunReceipt:
    organ_id = "PromptRetirementAuditor"
    t0 = time.perf_counter()
    artifact_path = consolidation_dir / "prompt_retirement_summary.json"
    before_sha = _file_canonical_sha256(artifact_path)

    if not _RETIRE_AVAILABLE:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="unavailable",
            invoked=False,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error="module_unavailable",
            summary={"available": False},
        )

    try:
        # audit_retirements() calls _emit_rsi_decision_effect() even when
        # dry_run=True unless RSI telemetry is suppressed, which would write to
        # <ops_dir>/capability_ledger.jsonl. Always suppress during dry_run
        # (and suppress duplicate emission during live runs since autowirer
        # owns ledger emission).
        if _suppress_rsi_telemetry is not None:
            with _suppress_rsi_telemetry():
                audit = _rsi_audit_retirements(
                    repo_root=repo_root,
                    ops_dir=ops_dir,
                    emit_patches=False,
                    dry_run=dry_run,
                )
        elif dry_run:
            # Fail closed when dry_run=True and telemetry suppression is unavailable
            # so dry_run never writes capability_ledger.jsonl or its lockfile.
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="unavailable",
                invoked=False,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=0,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error="rsi_telemetry_suppressor_unavailable",
                summary={"available": True, "telemetry_suppressor_available": False},
            )
        else:
            audit = _rsi_audit_retirements(
                repo_root=repo_root,
                ops_dir=ops_dir,
                emit_patches=False,
                dry_run=dry_run,
            )

        candidates = list(audit.get("candidates") or [])
        unrealized = list(audit.get("unrealized_potential") or [])
        expired_count = int(audit.get("expired_count", 0))
        stale_ss_count = int(audit.get("stale_smartscripts_count", 0))
        inputs_seen = len(candidates) + len(unrealized)

        if inputs_seen == 0:
            return _seal_organ_receipt(
                organ_id=organ_id,
                status="no_inputs",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=0,
                inputs_seen=0,
                malformed_count=0,
                outputs_written=(),
                artifact_path=str(artifact_path),
                before_sha256=before_sha,
                after_sha256=before_sha,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
                summary={
                    "expired_count": expired_count,
                    "stale_smartscripts_count": stale_ss_count,
                    "unrealized_potential_count": 0,
                    "candidates_count": 0,
                },
            )

        payload: dict[str, Any] = {
            "organ_id": organ_id,
            "schema_version": "PromptRetirementSummaryV1",
            "expired_count": expired_count,
            "stale_smartscripts_count": stale_ss_count,
            "unrealized_potential": unrealized,
            "candidates": candidates,
        }
        candidate_sha = _sha256_canonical(payload)
        outputs_written: list[str] = []
        changed = False
        after_sha = before_sha

        if not dry_run:
            if candidate_sha != before_sha:
                _atomic_write_json(artifact_path, payload)
                outputs_written.append(str(artifact_path))
                after_sha = _file_canonical_sha256(artifact_path)
                changed = after_sha != before_sha
            else:
                after_sha = before_sha
            queue_path_str = audit.get("queue_path")
            if candidates and isinstance(queue_path_str, str) and Path(queue_path_str).is_file():
                outputs_written.append(queue_path_str)

        receipt_id = f"pw-retire-{candidate_sha[:12]}"
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="ok",
            invoked=True,
            changed=changed,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=0,
            inputs_seen=inputs_seen,
            malformed_count=0,
            outputs_written=outputs_written,
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=None,
            summary={
                "expired_count": expired_count,
                "stale_smartscripts_count": stale_ss_count,
                "unrealized_potential_count": len(unrealized),
                "candidates_count": len(candidates),
                "candidate_sha256": candidate_sha,
            },
            receipt_id=receipt_id,
        )
    except Exception as exc:
        return _seal_organ_receipt(
            organ_id=organ_id,
            status="error",
            invoked=True,
            changed=False,
            provenance=provenance,
            dry_run=dry_run,
            crash_count=1,
            inputs_seen=0,
            malformed_count=0,
            outputs_written=(),
            artifact_path=str(artifact_path),
            before_sha256=before_sha,
            after_sha256=before_sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{type(exc).__name__}: {exc}",
            summary={"repo_root": str(repo_root)},
        )


# ---------------------------------------------------------------------------
# Pipeline Entry Point, Integrity Verification & Summary Formatting
# ---------------------------------------------------------------------------


def _resolve_requested_organs(
    organs: Sequence[str] | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return ``(requested, to_execute, skipped)`` preserving canonical order."""
    if organs is None:
        return POST_WAVE_ORGAN_IDS, POST_WAVE_ORGAN_IDS, ()
    req_set = {str(o).strip() for o in organs if isinstance(o, str) and str(o).strip()}
    to_execute = tuple(oid for oid in POST_WAVE_ORGAN_IDS if oid in req_set)
    skipped = tuple(oid for oid in POST_WAVE_ORGAN_IDS if oid not in req_set)
    requested = tuple(sorted(req_set))
    return requested, to_execute, skipped


def run_post_wave_consolidation_pipeline(
    ops_dir: Path | str,
    *,
    dry_run: bool = False,
    repo_root: Path | str | None = None,
    organs: Sequence[str] | None = None,
    emit_ledger: bool = True,
) -> PostWaveConsolidationReport:
    """Execute the 5-organ post-wave consolidation pipeline with tamper-evident receipts.

    Guarantees:
    - Fail-open per organ: exceptions and malformed JSONL never abort remaining organs.
    - Zero filesystem writes under ``ops_dir`` when ``dry_run=True`` (no artifact
      writes, no receipt log append, no capability ledger emission).
    - Exact before/after canonical SHA-256 digest comparison for ``changed``.
    """
    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    resolved_repo = Path(repo_root) if repo_root is not None else ops_path.parent
    consolidation_dir = ops_path / _CONSOLIDATION_SUBDIR
    provenance = "dry_run" if dry_run else "live_execution"
    run_id = f"pw-run-{uuid.uuid4().hex[:12]}"

    requested, to_execute, skipped = _resolve_requested_organs(organs)

    runners = {
        "VerifierBrierEngine": lambda: _run_verifier_brier_engine(
            ops_path, consolidation_dir, dry_run=dry_run, provenance=provenance
        ),
        "NegativeLedgerAntibodies": lambda: _run_negative_ledger_antibodies(
            ops_path, consolidation_dir, dry_run=dry_run, provenance=provenance
        ),
        "ShinkaNoveltyUCB1": lambda: _run_shinka_novelty_ucb1(
            ops_path, consolidation_dir, dry_run=dry_run, provenance=provenance
        ),
        "NativeWalMotifMiner": lambda: _run_native_wal_motif_miner(
            ops_path, consolidation_dir, dry_run=dry_run, provenance=provenance
        ),
        "PromptRetirementAuditor": lambda: _run_prompt_retirement_auditor(
            ops_path,
            consolidation_dir,
            repo_root=resolved_repo,
            dry_run=dry_run,
            provenance=provenance,
        ),
    }

    receipts: list[OrganRunReceipt] = []
    for organ_id in to_execute:
        try:
            receipt = runners[organ_id]()
        except Exception as exc:
            receipt = _seal_organ_receipt(
                organ_id=organ_id,
                status="error",
                invoked=True,
                changed=False,
                provenance=provenance,
                dry_run=dry_run,
                crash_count=1,
                inputs_seen=0,
                malformed_count=0,
                outputs_written=(),
                artifact_path=None,
                before_sha256="error",
                after_sha256="error",
                latency_ms=0.0,
                error=f"{type(exc).__name__}: {exc}",
                summary={},
            )
        receipts.append(receipt)

    organs_executed = tuple(r.organ_id for r in receipts if r.invoked)
    organs_effective = tuple(r.organ_id for r in receipts if r.changed and not dry_run)
    organs_errored = tuple(r.organ_id for r in receipts if r.crash_count > 0)
    total_crashes = sum(r.crash_count for r in receipts)
    any_changed = bool(organs_effective) and not dry_run

    if not organs_executed:
        agg_claimed = "AVAILABLE"
    elif any_changed and total_crashes == 0:
        agg_claimed = "EFFECTIVE"
    else:
        agg_claimed = "INVOKED"

    before_agg = _sha256_canonical(
        {r.organ_id: r.before_sha256 for r in receipts}
    )
    after_agg = _sha256_canonical(
        {r.organ_id: r.after_sha256 for r in receipts}
    )
    agg_contract, agg_effect = _build_contract_and_effect(
        producer_id=_PIPELINE_PRODUCER_ID,
        consumer_id=_PIPELINE_CONSUMER_ID,
        activation_mechanism="post_wave_consolidation_pipeline",
        changed=any_changed and total_crashes == 0,
        before=before_agg,
        after=after_agg,
        receipt_id=run_id,
        provenance=provenance,
        claimed_state=agg_claimed,
        crash_count=total_crashes,
    )

    receipts_ledger_path: str | None = None
    ledger_emitted = False

    if not dry_run:
        receipts_path = consolidation_dir / _RECEIPTS_FILENAME
        appended_any = False
        for rec in receipts:
            if _append_jsonl_fail_open(receipts_path, rec.to_dict()):
                appended_any = True
        if appended_any:
            receipts_ledger_path = str(receipts_path)

        if emit_ledger:
            for rec in receipts:
                if not rec.invoked:
                    continue
                if _emit_organ_ledger_fail_open(
                    ops_dir=ops_path,
                    organ_id=rec.organ_id,
                    phase="post_wave_consolidation",
                    invoked=rec.invoked,
                    effective=rec.changed and rec.crash_count == 0,
                    provenance=provenance,
                    latency_ms=rec.latency_ms,
                    decision_contract=rec.decision_contract,
                    decision_effect=rec.decision_effect,
                    detail={
                        "run_id": run_id,
                        "status": rec.status,
                        "inputs_seen": rec.inputs_seen,
                        "malformed_count": rec.malformed_count,
                        "receipt_sha256": rec.receipt_sha256,
                    },
                ):
                    ledger_emitted = True
            if _emit_organ_ledger_fail_open(
                ops_dir=ops_path,
                organ_id=_PIPELINE_PRODUCER_ID,
                phase="post_wave_consolidation_aggregate",
                invoked=bool(organs_executed),
                effective=any_changed and total_crashes == 0,
                provenance=provenance,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                decision_contract=agg_contract,
                decision_effect=agg_effect,
                detail={
                    "run_id": run_id,
                    "organs_executed": list(organs_executed),
                    "organs_effective": list(organs_effective),
                    "organs_errored": list(organs_errored),
                },
            ):
                ledger_emitted = True

    draft = PostWaveConsolidationReport(
        schema_version=_REPORT_SCHEMA_VERSION,
        run_id=run_id,
        timestamp_utc=_utc_now_iso(),
        ops_dir=str(ops_path),
        repo_root=str(resolved_repo),
        dry_run=dry_run,
        provenance=provenance,
        organs_requested=requested,
        organs_executed=organs_executed,
        organs_effective=organs_effective,
        organs_errored=organs_errored,
        organs_skipped=skipped,
        changed=any_changed,
        claimed_state=agg_claimed,
        crash_count=total_crashes,
        receipts=tuple(receipts),
        receipts_ledger_path=receipts_ledger_path,
        ledger_emitted=ledger_emitted,
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        decision_contract=agg_contract,
        decision_effect=agg_effect,
    )
    digest = _sha256_canonical(draft._body_dict())
    return replace(draft, receipt_sha256=digest)


def verify_receipt_integrity(receipt: Mapping[str, Any]) -> bool:
    """Verify canonical SHA-256 integrity of an organ receipt or aggregate report.

    Accepts either ``OrganRunReceipt.to_dict()`` or
    ``PostWaveConsolidationReport.to_dict()``. Returns ``False`` on non-mapping
    inputs, missing/invalid ``receipt_sha256``, missing contract/effect schemas,
    or any tampered field (including nested organ receipts).
    """
    try:
        if not isinstance(receipt, Mapping):
            return False
        recorded = receipt.get("receipt_sha256")
        if not _is_valid_sha256_hex(recorded):
            return False

        contract = receipt.get("decision_contract")
        effect = receipt.get("decision_effect")
        if not isinstance(contract, Mapping) or not isinstance(effect, Mapping):
            return False
        if contract.get("schema_version") != DECISION_CONTRACT_SCHEMA:
            return False
        if effect.get("schema_version") != DECISION_EFFECT_SCHEMA:
            return False

        # Recompute canonical digest over everything except receipt_sha256.
        body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
        expected = _sha256_canonical(body)
        if not hmac.compare_digest(str(recorded), expected):
            return False

        # If this is an aggregate report, recursively verify every organ receipt.
        nested = receipt.get("receipts")
        if nested is not None:
            if not isinstance(nested, Sequence) or isinstance(nested, (str, bytes)):
                return False
            for item in nested:
                if not verify_receipt_integrity(item):
                    return False

        return True
    except Exception:
        return False


def format_post_wave_summary(report: PostWaveConsolidationReport) -> str:
    """Format a concise human-readable summary of a post-wave consolidation run."""
    lines = [
        (
            f"Post-Wave Consolidation [{report.run_id}] "
            f"provenance={report.provenance} dry_run={report.dry_run} "
            f"changed={report.changed} state={report.claimed_state} "
            f"crashes={report.crash_count} sha256={report.receipt_sha256[:12]}"
        ),
        (
            f"  executed={len(report.organs_executed)} "
            f"effective={len(report.organs_effective)} "
            f"errored={len(report.organs_errored)} "
            f"skipped={len(report.organs_skipped)} "
            f"latency_ms={report.latency_ms:.1f}"
        ),
    ]
    for rec in report.receipts:
        err_part = f" error={rec.error}" if rec.error else ""
        lines.append(
            f"  - {rec.organ_id}: status={rec.status} state={rec.claimed_state} "
            f"changed={rec.changed} inputs={rec.inputs_seen} "
            f"malformed={rec.malformed_count} latency_ms={rec.latency_ms:.1f}{err_part}"
        )
    if report.receipts_ledger_path:
        lines.append(f"  receipts_ledger={report.receipts_ledger_path}")
    return "\n".join(lines)
