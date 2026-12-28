"""Thin compatibility facade for the 5-organ post-wave consolidation pipeline."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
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

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    build_decision_envelope as _brier_env,
    load_predictions as _brier_load,
    recalibrate_verifiers as _brier_recal,
    score_all_verifiers as _brier_score,
)
from fractalpus.evolution.shinka_novelty_ucb1 import (
    DEFAULT_MUTATION_OPERATORS as _SHINKA_OPS,
    ShinkaNoveltyFilter as _Novelty,
    UCB1OperatorBandit as _Bandit,
    extract_e_value_delta as _e_delta,
)
from fractalpus.immune.negative_ledger_antibodies import (
    compile_antibodies as _ab_compile,
    load_antibodies as _ab_load,
    mine_negative_ledger as _ab_mine,
    save_antibodies as _ab_save,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.rsi.retire import audit_retirements as _audit_retirements
from fractalpus.smartscripts.native_wal_motif_miner import (
    build_decision_receipts as _wal_receipts,
    build_roi_report as _wal_roi,
    load_wal_events as _wal_load,
    mine_wal_motifs as _wal_mine,
)

try:
    from fractalpus.rsi._io import suppress_rsi_telemetry as _suppress_rsi
except ImportError:  # pragma: no cover - fail closed on dry_run if absent
    _suppress_rsi = None  # type: ignore[assignment]

try:
    from fractalpus.storage_io import (
        file_lock as _flock,
        locked_append_jsonl as _lappend,
    )
except ImportError:  # pragma: no cover
    _flock = None  # type: ignore[assignment]
    _lappend = None  # type: ignore[assignment]


POST_WAVE_ORGAN_IDS: tuple[str, ...] = (
    "VerifierBrierEngine",
    "NegativeLedgerAntibodies",
    "ShinkaNoveltyUCB1",
    "NativeWalMotifMiner",
    "PromptRetirementAuditor",
)

_PIPE_ID = "fractalpus.consolidation.post_wave_organ_autowirer"
_CONSUMERS = {
    "VerifierBrierEngine": "merge_quorum_gate",
    "NegativeLedgerAntibodies": "fractalpus.bus.dispatch",
    "ShinkaNoveltyUCB1": "fractalpus.evolution.mutation_scheduler",
    "NativeWalMotifMiner": "fractalpus.smartscripts.compiler",
    "PromptRetirementAuditor": "fractalpus.rsi.adapter_closeout_consumer",
}
_MECHS = {
    "VerifierBrierEngine": "post_wave_autowirer:verifier_brier_engine",
    "NegativeLedgerAntibodies": "post_wave_autowirer:negative_ledger_antibodies",
    "ShinkaNoveltyUCB1": "post_wave_autowirer:shinka_novelty_ucb1",
    "NativeWalMotifMiner": "post_wave_autowirer:native_wal_motif_miner",
    "PromptRetirementAuditor": "post_wave_autowirer:prompt_retirement_auditor",
}
_VOLATILE_AB = frozenset({"created_at", "updated_at"})
_HEX = frozenset("0123456789abcdef")
_RECEIPTS_FILE = "post_wave_autowire_receipts.jsonl"

__all__ = [
    "POST_WAVE_ORGAN_IDS",
    "OrganRunReceipt",
    "PostWaveConsolidationReport",
    "run_post_wave_consolidation_pipeline",
    "verify_receipt_integrity",
    "format_post_wave_summary",
]


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canon(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _strip(obj: Any, drop: frozenset[str]) -> Any:
    if isinstance(obj, Mapping):
        return {k: _strip(v, drop) for k, v in obj.items() if k not in drop}
    if isinstance(obj, list):
        return [_strip(item, drop) for item in obj]
    return obj


def _fsha(path: Path, drop: frozenset[str] = frozenset()) -> str:
    if not path.is_file():
        return "absent"
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return hashlib.sha256(raw).hexdigest()
    return _sha(_strip(data, drop) if drop else data)


def _wjson(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _rjsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    if not path.is_file():
        return [], 0
    rows: list[dict[str, Any]] = []
    bad = 0
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                bad += 1
                continue
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                bad += 1
    return rows, bad


def _env(
    pid: str,
    cid: str,
    mech: str,
    changed: bool,
    before: str,
    after: str,
    rid: str,
    prov: str,
    state: str,
    crash: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": pid,
        "identified_consumer": cid,
        "activation_mechanism": mech,
        "default_on": True,
    }
    effect = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": pid,
        "claimed_state": state,
        "provenance": prov,
        "crash_count": crash,
        "behavioral_delta": {
            "changed": changed,
            "before": before,
            "after": after,
            "receipt_id": rid,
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

    def to_dict(self) -> dict[str, Any]:
        body = {k: v for k, v in asdict(self).items() if k != "receipt_sha256"}
        body["receipt_sha256"] = self.receipt_sha256 or _sha(body)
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

    def to_dict(self) -> dict[str, Any]:
        body = {k: v for k, v in asdict(self).items() if k != "receipt_sha256"}
        body["receipt_sha256"] = self.receipt_sha256 or _sha(body)
        return body


def _seal(
    organ_id: str,
    status: str,
    invoked: bool,
    changed: bool,
    prov: str,
    dry_run: bool,
    crash: int,
    seen: int,
    bad: int,
    outs: Sequence[str],
    art: str | None,
    before: str,
    after: str,
    lat: float,
    err: str | None,
    summary: Mapping[str, Any],
    ce: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
    rid: str | None = None,
) -> OrganRunReceipt:
    eff = bool(changed and not dry_run and crash == 0)
    state = "AVAILABLE" if not invoked else ("EFFECTIVE" if eff else "INVOKED")
    eid = rid or f"pw-{organ_id.lower()}-{uuid.uuid4().hex[:12]}"
    if ce:
        contract, effect = dict(ce[0]), dict(ce[1])
        contract.update(
            schema_version=DECISION_CONTRACT_SCHEMA,
            producer_id=organ_id,
            default_on=True,
        )
        effect.update(
            schema_version=DECISION_EFFECT_SCHEMA,
            producer_id=organ_id,
            claimed_state=state,
            provenance=prov,
            crash_count=crash,
            behavioral_delta={
                "changed": eff,
                "before": before,
                "after": after,
                "receipt_id": eid,
            },
        )
    else:
        contract, effect = _env(
            organ_id,
            _CONSUMERS.get(organ_id, "fractalpus.consolidation.sleep_engine"),
            _MECHS.get(organ_id, f"post_wave_autowirer:{organ_id}"),
            eff,
            before,
            after,
            eid,
            prov,
            state,
            crash,
        )
    rec = OrganRunReceipt(
        organ_id,
        eid,
        _utc(),
        status,
        invoked,
        eff,
        state,
        prov,
        dry_run,
        crash,
        seen,
        bad,
        tuple(outs),
        art,
        before,
        after,
        round(lat, 3),
        err,
        dict(summary),
        contract,
        effect,
    )
    digest = _sha({k: v for k, v in asdict(rec).items() if k != "receipt_sha256"})
    return replace(rec, receipt_sha256=digest)


def _commit(
    art: Path,
    payload: Any,
    before: str,
    dry_run: bool,
    write_fn: Callable[[Path, Any], None] = _wjson,
    drop: frozenset[str] = frozenset(),
    force_skip: bool = False,
) -> tuple[bool, str, list[str], str]:
    csha = _sha(_strip(payload, drop) if drop else payload)
    if dry_run or force_skip or csha == before:
        return False, before, [], csha
    write_fn(art, payload)
    after = _fsha(art, drop)
    return after != before, after, [str(art)], csha


def _run_brier(ops: Path, cdir: Path, dry: bool, prov: str) -> OrganRunReceipt:
    oid = "VerifierBrierEngine"
    art = cdir / "verifier_brier_summary.json"
    inp = ops / "verifier_predictions.jsonl"
    t0 = time.perf_counter()
    before = _fsha(art)
    try:
        preds, quar = _brier_load(inp)
        seen, bad = len(preds), len(quar)
        if not seen:
            status = "empty_inputs" if inp.is_file() else "no_inputs"
            return _seal(
                oid, status, True, False, prov, dry, 0, 0, bad, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {"input_path": str(inp)},
            )
        sc = _brier_score(preds, ops_dir=None, provenance=prov)
        rc = _brier_recal(preds, method="all", ops_dir=None, provenance=prov)
        recal_keys = (
            "method", "verifiers", "quorum_weights",
            "normalized_weights", "total_records", "scored_records",
        )
        payload = {
            "organ_id": oid,
            "schema_version": "VerifierBrierSummaryV1",
            "input_file": inp.name,
            "total_records": sc["total_records"],
            "scored_records": sc["scored_records"],
            "quarantined_count": bad,
            "reports": sc["reports"],
            "quorum_weights": sc["quorum_weights"],
            "normalized_weights": sc["normalized_weights"],
            "recalibration": {k: rc[k] for k in recal_keys},
        }
        chg, after, outs, csha = _commit(art, payload, before, dry)
        rid = f"pw-brier-{csha[:12]}"
        ce = _brier_env(
            oid, _CONSUMERS[oid], _MECHS[oid],
            before=before, after=after, receipt_id=rid,
            provenance=prov, effective=chg,
        )
        return _seal(
            oid, "ok", True, chg, prov, dry, 0, seen, bad, outs,
            str(art), before, after, (time.perf_counter() - t0) * 1000,
            None, {"verifier_count": len(sc["reports"]), "candidate_sha256": csha},
            ce, rid,
        )
    except Exception as exc:
        return _seal(
            oid, "error", True, False, prov, dry, 1, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            f"{type(exc).__name__}: {exc}", {},
        )


def _run_antibodies(ops: Path, cdir: Path, dry: bool, prov: str) -> OrganRunReceipt:
    oid = "NegativeLedgerAntibodies"
    art = cdir / "compiled_antibodies.json"
    gy = ops / "graveyard.jsonl"
    nl = ops / "negative_ledger.jsonl"
    t0 = time.perf_counter()
    before = _fsha(art, _VOLATILE_AB)
    try:
        entries, sk = _ab_mine(
            graveyard_path=gy if gy.is_file() else None,
            negative_ledger_path=nl if nl.is_file() else None,
        )
        existing, esk = _ab_load(art)
        seen, bad = len(entries), sk + esk
        any_in = gy.is_file() or nl.is_file()
        if not seen and not (any_in and existing):
            status = "empty_inputs" if any_in else "no_inputs"
            return _seal(
                oid, status, True, False, prov, dry, 0, 0, bad, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {"compiled_count": 0},
            )
        compiled = _ab_compile(entries)
        chg, after, outs, csha = _commit(
            art,
            [ab.to_dict() for ab in compiled],
            before,
            dry,
            lambda path, _payload: _ab_save(compiled, path),
            _VOLATILE_AB,
        )
        return _seal(
            oid, "ok", True, chg, prov, dry, 0, seen, bad, outs,
            str(art), before, after, (time.perf_counter() - t0) * 1000,
            None, {"compiled_count": len(compiled), "candidate_sha256": csha},
            rid=f"pw-antibody-{csha[:12]}",
        )
    except Exception as exc:
        return _seal(
            oid, "error", True, False, prov, dry, 1, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            f"{type(exc).__name__}: {exc}", {},
        )


def _run_shinka(ops: Path, cdir: Path, dry: bool, prov: str) -> OrganRunReceipt:
    oid = "ShinkaNoveltyUCB1"
    art = cdir / "shinka_ucb1_state.json"
    t0 = time.perf_counter()
    before = _fsha(art)
    try:
        ctx = (
            _flock(art.with_suffix(".json.lock"))
            if (not dry and _flock)
            else nullcontext()
        )
        with ctx:
            before = _fsha(art)
            raw_state = (
                json.loads(art.read_text(encoding="utf-8-sig"))
                if art.is_file()
                else {}
            )
            st = raw_state if isinstance(raw_state, dict) else {}
            ops_l = list(_SHINKA_OPS)
            hist = [
                x
                for x in (st.get("history") or ())
                if isinstance(x, Mapping)
                and isinstance(x.get("operator"), str)
                and x["operator"].strip()
                and not isinstance(x.get("reward"), bool)
                and isinstance(x.get("reward"), (int, float))
                and math.isfinite(float(x["reward"]))
            ]
            arch = [
                x
                for x in (st.get("novelty_archive") or ())
                if isinstance(x, Mapping)
                and str(x.get("candidate_id") or "").strip()
                and isinstance(x.get("source"), str)
                and x["source"].strip()
            ]
            so_k = {str(x.get("event_key", "")) for x in hist if x.get("event_key")}
            so_id = {str(x.get("record_id", "")) for x in hist if x.get("record_id")}
            sc_k = {str(x.get("event_key", "")) for x in arch if x.get("event_key")}
            sc_id = {str(x.get("record_id", "")) for x in arch if x.get("record_id")}
            for item in hist:
                op_name = str(item.get("operator", "")).strip()
                if op_name and op_name not in ops_l:
                    ops_l.append(op_name)

            bad = 0
            seen = 0
            any_in = False
            p_out: list[tuple[str, str | None, str, float]] = []
            p_cand: list[tuple[str, str | None, str, str]] = []
            sources = (
                "arena_trajectory.jsonl",
                "routing_ledger.jsonl",
                "tier_outcomes.jsonl",
                "shinka_candidates.jsonl",
            )
            op_keys = (
                "mutation_operator", "operator", "selected_operator",
                "operator_name", "mutation_op",
            )
            for name in sources:
                sp = ops / name
                if not sp.is_file():
                    continue
                any_in = True
                rows, num_bad = _rjsonl(sp)
                bad += num_bad
                seen += len(rows)
                ckeys = (
                    ("source", "code", "diff", "patch", "candidate_source", "content")
                    if name == "shinka_candidates.jsonl"
                    else ("code", "diff", "patch", "candidate_source", "content")
                )
                for idx, rec in enumerate(rows):
                    raw_id = str(rec.get("receipt_id") or rec.get("id") or "").strip()
                    rk = f"{name}:id:{raw_id}" if raw_id else None
                    ek = f"{name}:{raw_id or idx}:{_sha(rec)[:16]}"
                    op = next(
                        (
                            str(rec[k]).strip()
                            for k in op_keys
                            if isinstance(rec.get(k), str) and rec[k].strip()
                        ),
                        None,
                    )
                    if op and ek not in so_k and (rk is None or rk not in so_id):
                        try:
                            rew = _e_delta(rec)
                        except (ValueError, TypeError):
                            rew = None
                        if rew is not None and math.isfinite(rew):
                            if op not in ops_l:
                                ops_l.append(op)
                            p_out.append((ek, rk, op, float(rew)))
                            so_k.add(ek)
                            if rk:
                                so_id.add(rk)
                    src = next(
                        (
                            rec[k]
                            for k in ckeys
                            if isinstance(rec.get(k), str) and rec[k].strip()
                        ),
                        None,
                    )
                    if src and ek not in sc_k and (rk is None or rk not in sc_id):
                        cid = str(
                            rec.get("candidate_id")
                            or rec.get("id")
                            or f"{sp.stem}-{idx}"
                        ).strip()
                        p_cand.append((ek, rk, cid, src))
                        sc_k.add(ek)
                        if rk:
                            sc_id.add(rk)

            bandit = _Bandit(operators=tuple(ops_l))
            nov = _Novelty(auto_archive=True)
            for item in hist:
                bandit.record_outcome(item["operator"], float(item["reward"]))
            for ek, rk, op, rew in p_out:
                ent: dict[str, Any] = {
                    "event_key": ek,
                    "operator": op,
                    "reward": float(bandit.record_outcome(op, rew)),
                }
                if rk:
                    ent["record_id"] = rk
                hist.append(ent)
            for item in arch:
                if item.get("accepted", True):
                    nov.register(item["candidate_id"], item["source"])
            for ek, rk, cid, src in p_cand:
                dec = nov.evaluate(src, candidate_id=cid, record=True)
                ent = {
                    "event_key": ek,
                    "candidate_id": cid,
                    "source": src,
                    "wl_signature": dec.wl_signature,
                    "accepted": dec.accepted,
                    "similarity": round(float(dec.similarity), 6),
                    "reason": dec.reason,
                }
                if rk:
                    ent["record_id"] = rk
                arch.append(ent)

            new_obs = len(p_out) + len(p_cand)
            if not new_obs and not hist and not arch:
                status = "empty_inputs" if any_in else "no_inputs"
                return _seal(
                    oid, status, True, False, prov, dry, 0, seen, bad, (),
                    str(art), before, before, (time.perf_counter() - t0) * 1000,
                    None, {"new_outcomes": 0, "new_candidates": 0},
                )
            det_telemetry = {
                k: v for k, v in nov.telemetry().items() if k != "avg_latency_ms"
            }
            payload = {
                "organ_id": oid,
                "schema_version": "ShinkaUCB1StateV1",
                "operators": ops_l,
                "recommended_operator": bandit.select_operator(),
                "history": hist,
                "bandit_summary": bandit.summary(),
                "novelty_archive": arch,
                "novelty_telemetry": det_telemetry,
            }
            chg, after, outs, csha = _commit(
                art, payload, before, dry, force_skip=(new_obs == 0)
            )
        return _seal(
            oid, "ok", True, chg, prov, dry, 0, seen, bad, outs,
            str(art), before, after, (time.perf_counter() - t0) * 1000,
            None,
            {
                "new_outcomes": len(p_out),
                "new_candidates": len(p_cand),
                "candidate_sha256": csha,
            },
            rid=f"pw-shinka-{csha[:12]}",
        )
    except Exception as exc:
        return _seal(
            oid, "error", True, False, prov, dry, 1, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            f"{type(exc).__name__}: {exc}", {},
        )


def _run_wal(ops: Path, cdir: Path, dry: bool, prov: str) -> OrganRunReceipt:
    oid = "NativeWalMotifMiner"
    art = cdir / "wal_motifs_summary.json"
    t0 = time.perf_counter()
    primary = ops / "wal" / "post_tool_use.jsonl"
    wp = primary if primary.is_file() else ops / "trajectories.wal.jsonl"
    before = _fsha(art)
    try:
        if not wp.is_file():
            return _seal(
                oid, "no_inputs", True, False, prov, dry, 0, 0, 0, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {},
            )
        evs, stats = _wal_load(wp)
        seen, bad = len(evs), int(stats.get("malformed_lines", 0))
        if not seen:
            return _seal(
                oid, "empty_inputs", True, False, prov, dry, 0, 0, bad, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {},
            )
        mined = _wal_mine(wp, ops_dir=None, emit_receipt=False, provenance=prov)
        roi = _wal_roi(wal_path=wp, ops_dir=None, emit_receipt=False, provenance=prov)
        savings = sum(
            float(mined.get(k, 0) or 0)
            for k in ("total_tokens_saved", "total_latency_saved_ms", "total_usd_saved")
        )
        if not int(mined.get("admitted_count", 0)) and savings <= 0:
            return _seal(
                oid, "no_motifs", True, False, prov, dry, 0, seen, bad, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {"admitted_count": 0},
            )
        mkeys = (
            "events_loaded", "malformed_lines", "sessions_count",
            "motifs_total", "admitted_count", "rejected_count", "motifs",
            "total_tokens_saved", "total_latency_saved_ms",
            "total_usd_saved", "pricing_basis",
        )
        rkeys = (
            "projected_tokens_saved", "projected_latency_saved_ms",
            "projected_usd_saved", "realized_tokens_saved",
            "realized_latency_saved_ms", "realized_usd_saved",
            "total_tokens_saved", "total_latency_saved_ms", "total_usd_saved",
        )
        wal_file = wp.relative_to(ops).as_posix() if wp.is_relative_to(ops) else wp.name
        payload = {
            "organ_id": oid,
            "schema_version": "WalMotifsSummaryV1",
            "wal_file": wal_file,
            **{k: mined[k] for k in mkeys},
            "roi": {k: roi[k] for k in rkeys},
        }
        chg, after, outs, csha = _commit(art, payload, before, dry)
        rid = f"pw-wal-{csha[:12]}"
        built = _wal_receipts(
            action="post_wave_wal_motif_mining",
            receipt_id=rid,
            before=before,
            after=after,
            changed=chg,
            ops_dir=None,
            tokens_saved_est=mined["total_tokens_saved"],
            cost_usd_saved=mined["total_usd_saved"],
            latency_ms=(time.perf_counter() - t0) * 1000,
            provenance=prov,
        )
        return _seal(
            oid, "ok", True, chg, prov, dry, 0, seen, bad, outs,
            str(art), before, after, (time.perf_counter() - t0) * 1000,
            None,
            {"admitted_count": mined["admitted_count"], "candidate_sha256": csha},
            (built["decision_contract"], built["decision_effect"]),
            rid,
        )
    except Exception as exc:
        return _seal(
            oid, "error", True, False, prov, dry, 1, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            f"{type(exc).__name__}: {exc}", {},
        )


def _run_retire(
    ops: Path, cdir: Path, repo: Path, dry: bool, prov: str
) -> OrganRunReceipt:
    oid = "PromptRetirementAuditor"
    art = cdir / "prompt_retirement_summary.json"
    t0 = time.perf_counter()
    before = _fsha(art)
    if dry and _suppress_rsi is None:
        return _seal(
            oid, "unavailable", False, False, prov, dry, 0, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            "rsi_telemetry_suppressor_unavailable", {},
        )
    try:
        with (_suppress_rsi() if _suppress_rsi else nullcontext()):
            audit = _audit_retirements(
                repo_root=repo,
                ops_dir=ops,
                emit_patches=False,
                dry_run=dry,
            )
        cands = list(audit.get("candidates") or [])
        unreal = list(audit.get("unrealized_potential") or [])
        seen = len(cands) + len(unreal)
        if not seen:
            return _seal(
                oid, "no_inputs", True, False, prov, dry, 0, 0, 0, (),
                str(art), before, before, (time.perf_counter() - t0) * 1000,
                None, {"candidates_count": 0},
            )
        payload = {
            "organ_id": oid,
            "schema_version": "PromptRetirementSummaryV1",
            "expired_count": int(audit.get("expired_count", 0)),
            "stale_smartscripts_count": int(audit.get("stale_smartscripts_count", 0)),
            "unrealized_potential": unreal,
            "candidates": cands,
        }
        chg, after, outs, csha = _commit(art, payload, before, dry)
        qp = audit.get("queue_path")
        if not dry and cands and isinstance(qp, str) and Path(qp).is_file():
            outs.append(qp)
        return _seal(
            oid, "ok", True, chg, prov, dry, 0, seen, 0, outs,
            str(art), before, after, (time.perf_counter() - t0) * 1000,
            None, {"candidates_count": len(cands), "candidate_sha256": csha},
            rid=f"pw-retire-{csha[:12]}",
        )
    except Exception as exc:
        return _seal(
            oid, "error", True, False, prov, dry, 1, 0, 0, (),
            str(art), before, before, (time.perf_counter() - t0) * 1000,
            f"{type(exc).__name__}: {exc}", {},
        )


def _append_receipt_fail_open(path: Path, record: Mapping[str, Any]) -> bool:
    try:
        if _lappend:
            _lappend(path, dict(record))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(_canon(dict(record)) + "\n")
        return True
    except Exception:
        return False


def _emit_ledger_fail_open(
    *,
    ops_dir: Path,
    organ_id: str,
    phase: str,
    invoked: bool,
    effective: bool,
    latency_ms: float,
    provenance: str,
    decision_contract: Mapping[str, Any],
    decision_effect: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> bool:
    try:
        res = record_organ_activation(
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
        return res is not None
    except Exception:
        return False


def run_post_wave_consolidation_pipeline(
    ops_dir: Path | str,
    *,
    dry_run: bool = False,
    repo_root: Path | str | None = None,
    organs: Sequence[str] | None = None,
    emit_ledger: bool = True,
) -> PostWaveConsolidationReport:
    """Execute the 5-organ post-wave consolidation pipeline with signed receipts."""
    t0 = time.perf_counter()
    ops = Path(ops_dir)
    repo = Path(repo_root) if repo_root is not None else ops.parent
    cdir = ops / "consolidation"
    prov = "dry_run" if dry_run else "live_execution"
    run_id = f"pw-run-{uuid.uuid4().hex[:12]}"

    if organs is None:
        req_set = set(POST_WAVE_ORGAN_IDS)
        requested = POST_WAVE_ORGAN_IDS
    else:
        req_set = {str(o).strip() for o in organs if isinstance(o, str) and o.strip()}
        requested = tuple(sorted(req_set))
    to_run = tuple(o for o in POST_WAVE_ORGAN_IDS if o in req_set)
    skipped = tuple(o for o in POST_WAVE_ORGAN_IDS if o not in req_set)

    dispatch = {
        "VerifierBrierEngine": lambda: _run_brier(ops, cdir, dry_run, prov),
        "NegativeLedgerAntibodies": lambda: _run_antibodies(ops, cdir, dry_run, prov),
        "ShinkaNoveltyUCB1": lambda: _run_shinka(ops, cdir, dry_run, prov),
        "NativeWalMotifMiner": lambda: _run_wal(ops, cdir, dry_run, prov),
        "PromptRetirementAuditor": lambda: _run_retire(ops, cdir, repo, dry_run, prov),
    }
    receipts = tuple(dispatch[oid]() for oid in to_run)

    executed = tuple(r.organ_id for r in receipts if r.invoked)
    effective = tuple(r.organ_id for r in receipts if r.changed and not dry_run)
    errored = tuple(r.organ_id for r in receipts if r.crash_count > 0)
    crashes = sum(r.crash_count for r in receipts)
    changed = bool(effective) and not dry_run

    if not executed:
        state = "AVAILABLE"
    elif changed and not crashes:
        state = "EFFECTIVE"
    else:
        state = "INVOKED"

    before_agg = _sha({r.organ_id: r.before_sha256 for r in receipts})
    after_agg = _sha({r.organ_id: r.after_sha256 for r in receipts})
    contract, effect = _env(
        _PIPE_ID,
        "fractalpus.consolidation.sleep_engine",
        "post_wave_consolidation_pipeline",
        changed and not crashes,
        before_agg,
        after_agg,
        run_id,
        prov,
        state,
        crashes,
    )

    rpath: str | None = None
    emitted = False
    if not dry_run:
        rp = cdir / _RECEIPTS_FILE
        appended = False
        for rec in receipts:
            if _append_receipt_fail_open(rp, rec.to_dict()):
                appended = True
        rpath = str(rp) if appended else None

        if emit_ledger:
            for rec in receipts:
                if not rec.invoked:
                    continue
                ok = _emit_ledger_fail_open(
                    ops_dir=ops,
                    organ_id=rec.organ_id,
                    phase="post_wave_consolidation",
                    invoked=True,
                    effective=rec.changed and not rec.crash_count,
                    latency_ms=rec.latency_ms,
                    provenance=prov,
                    decision_contract=rec.decision_contract,
                    decision_effect=rec.decision_effect,
                    detail={
                        "run_id": run_id,
                        "status": rec.status,
                        "receipt_sha256": rec.receipt_sha256,
                    },
                )
                emitted = emitted or ok
            agg_ok = _emit_ledger_fail_open(
                ops_dir=ops,
                organ_id=_PIPE_ID,
                phase="post_wave_consolidation_aggregate",
                invoked=bool(executed),
                effective=changed and not crashes,
                latency_ms=(time.perf_counter() - t0) * 1000,
                provenance=prov,
                decision_contract=contract,
                decision_effect=effect,
                detail={"run_id": run_id},
            )
            emitted = emitted or agg_ok

    rep = PostWaveConsolidationReport(
        "PostWaveConsolidationReportV1",
        run_id,
        _utc(),
        str(ops),
        str(repo),
        dry_run,
        prov,
        requested,
        executed,
        effective,
        errored,
        skipped,
        changed,
        state,
        crashes,
        receipts,
        rpath,
        emitted,
        round((time.perf_counter() - t0) * 1000, 3),
        contract,
        effect,
    )
    digest = _sha({k: v for k, v in asdict(rep).items() if k != "receipt_sha256"})
    return replace(rep, receipt_sha256=digest)


def verify_receipt_integrity(receipt: Mapping[str, Any]) -> bool:
    """Verify canonical SHA-256 integrity of an organ receipt or aggregate report."""
    try:
        if not isinstance(receipt, Mapping):
            return False
        rec = receipt.get("receipt_sha256")
        if not (isinstance(rec, str) and len(rec) == 64 and all(ch in _HEX for ch in rec)):
            return False
        contract = receipt.get("decision_contract")
        effect = receipt.get("decision_effect")
        if not isinstance(contract, Mapping) or not isinstance(effect, Mapping):
            return False
        if contract.get("schema_version") != DECISION_CONTRACT_SCHEMA:
            return False
        if effect.get("schema_version") != DECISION_EFFECT_SCHEMA:
            return False
        body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
        if not hmac.compare_digest(rec, _sha(body)):
            return False
        nested = receipt.get("receipts")
        if nested is None:
            return True
        if not isinstance(nested, Sequence) or isinstance(nested, (str, bytes)):
            return False
        return all(verify_receipt_integrity(item) for item in nested)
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
        )
    ]
    for rec in report.receipts:
        err_part = f" error={rec.error}" if rec.error else ""
        lines.append(
            f"  - {rec.organ_id}: status={rec.status} state={rec.claimed_state} "
            f"changed={rec.changed} inputs={rec.inputs_seen} "
            f"malformed={rec.malformed_count} latency_ms={rec.latency_ms:.1f}{err_part}"
        )
    return "\n".join(lines)
