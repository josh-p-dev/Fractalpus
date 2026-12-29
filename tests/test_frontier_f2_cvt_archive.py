"""Behavioral falsification tests for Frontier F2: CVT-MAP-Elites + CMA-ME/CMA-MAE.

Covers:
1. Deterministic CVT tessellation (2D, 6D, 10D) and canonical lowest-index tie-breaking.
2. Bounded covariance and step-size stability over 550+ CMAMEScheduler iterations
   across all three emitters, plus exact CMA-MAE soft threshold adaptation.
3. Multi-threaded concurrent archive linearizability via ``insert_atomic`` with
   zero lost updates, zero JSONL corruption, and valid disk reload.
4. Frozen centroid versioning and fail-closed signed admission receipt gate.
5. Real end-to-end consumer wiring in ``update_archive_from_outcomes`` with
   existing MAP-Elites compatibility, CVT archive/journal persistence, and
   honest ``capability_ledger.jsonl`` receipts.
"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any

import pytest

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.map_elites.cvt_archive import (
    DEFAULT_CVT_ARCHIVE_PATH,
    DEFAULT_CVT_JOURNAL_PATH,
    AdmissionReceipt,
    CentroidVersionError,
    CMAMEScheduler,
    CVTArchive,
    CVTArchiveConfig,
    EmitterConfig,
    ImprovementEmitter,
    OptimizingEmitter,
    RandomDirectionEmitter,
    UnsignedAdmissionError,
    compute_centroid_version,
    create_admission_receipt,
    verify_admission_receipt,
)
from fractalpus.map_elites.runtime import update_archive_from_outcomes


def _make_axes(dim: int) -> tuple[str, ...]:
    return tuple(f"axis_{i}" for i in range(dim))


def _make_archive_with_centroids(
    centroids: tuple[tuple[float, ...], ...],
    *,
    axes: tuple[str, ...] = ("x", "y"),
    bounds: tuple[tuple[float, float], ...] | None = None,
    alpha: float = 0.05,
    f_min: float = 0.0,
    archive_path: Path | None = None,
    journal_path: Path | None = None,
) -> CVTArchive:
    """Construct a CVTArchive with explicit frozen centroids via from_dict."""
    dim = len(axes)
    resolved_bounds = bounds if bounds is not None else tuple((0.0, 1.0) for _ in range(dim))
    cv = compute_centroid_version(centroids, axes, resolved_bounds)
    cfg = CVTArchiveConfig(
        axes=axes,
        bounds=resolved_bounds,
        n_niches=len(centroids),
        alpha=alpha,
        f_min=f_min,
        archive_path=archive_path,
        journal_path=journal_path,
    )
    probe = CVTArchive(cfg)
    data = probe.to_dict()
    data["centroids"] = [list(c) for c in centroids]
    data["centroid_version"] = cv
    data["elites"] = {}
    data["thresholds"] = [float(f_min) for _ in range(len(centroids))]
    loaded = CVTArchive.from_dict(data)
    if archive_path is not None:
        loaded.save(archive_path)
    return loaded


def _find_cvt_ledger_event(ledger_path: Path) -> dict[str, Any] | None:
    if not ledger_path.is_file():
        return None
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        detail = obj.get("detail") if isinstance(obj.get("detail"), dict) else {}
        dc = obj.get("decision_contract")
        if not isinstance(dc, dict):
            dc = detail.get("decision_contract") if isinstance(detail.get("decision_contract"), dict) else {}
        if dc.get("identified_consumer") == "map_elites.runtime.update_archive_from_outcomes":
            return obj
    return None


def _extract_contract_and_effect(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    dc = event.get("decision_contract")
    if not isinstance(dc, dict):
        dc = detail.get("decision_contract") if isinstance(detail.get("decision_contract"), dict) else {}
    de = event.get("decision_effect")
    if not isinstance(de, dict):
        de = detail.get("decision_effect") if isinstance(detail.get("decision_effect"), dict) else {}
    return dc, de


# ---------------------------------------------------------------------------
# 1. Deterministic CVT & Canonical Tie-Breaking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dim", [2, 6, 10])
def test_deterministic_cvt_same_seed_across_dimensions(dim: int) -> None:
    axes = _make_axes(dim)
    cfg_a = CVTArchiveConfig(axes=axes, n_niches=16, seed=1337, n_samples=256, max_lloyd_iters=25)
    cfg_b = CVTArchiveConfig(axes=axes, n_niches=16, seed=1337, n_samples=256, max_lloyd_iters=25)
    cfg_diff = CVTArchiveConfig(axes=axes, n_niches=16, seed=9999, n_samples=256, max_lloyd_iters=25)

    arch_a = CVTArchive(cfg_a)
    arch_b = CVTArchive(cfg_b)
    arch_diff = CVTArchive(cfg_diff)

    assert arch_a.dim == dim
    assert arch_a.centroids == arch_b.centroids
    assert arch_a.centroid_version == arch_b.centroid_version
    assert arch_a.centroid_version != arch_diff.centroid_version
    assert arch_a.centroids != arch_diff.centroids

    # Verify bit-identical cell assignments across deterministic probe descriptors
    for step in range(40):
        point = tuple(((step * 37 + j * 13) % 101) / 100.0 for j in range(dim))
        niche_a = arch_a.assign_niche(point)
        niche_b = arch_b.assign_niche(point)
        assert niche_a == niche_b
        assert 0 <= niche_a < 16

        # Mapping form must produce identical niche assignment
        mapping_point = {axes[j]: point[j] for j in range(dim)}
        assert arch_a.assign_niche(mapping_point) == niche_a


def test_canonical_tie_breaking_lowest_centroid_index() -> None:
    forward = _make_archive_with_centroids(((0.0, 0.0), (1.0, 1.0)), axes=("x", "y"))
    reversed_arch = _make_archive_with_centroids(((1.0, 1.0), (0.0, 0.0)), axes=("x", "y"))

    # Exact midpoint (0.5, 0.5) has squared distance 0.5 to both centroids;
    # canonical tie-breaking must always pick index 0 regardless of order.
    assert forward.assign_niche((0.5, 0.5)) == 0
    assert reversed_arch.assign_niche((0.5, 0.5)) == 0

    # Non-equidistant points still route to the true nearest centroid.
    assert forward.assign_niche((0.1, 0.1)) == 0
    assert forward.assign_niche((0.9, 0.9)) == 1
    assert reversed_arch.assign_niche((0.9, 0.9)) == 0
    assert reversed_arch.assign_niche((0.1, 0.1)) == 1

    # 3-way tie at circumcenter of equilateral-like symmetric triangle (using exact rationals).
    tri_a = _make_archive_with_centroids(((0.0, 0.0), (1.0, 0.0), (0.5, 0.5)), axes=("x", "y"))
    # Wait: (0.5, 0.0) is equidistant from (0, 0) and (1, 0) with d^2 = 0.25, and also from (0.5, 0.5) with d^2 = 0.25!
    tri_b = _make_archive_with_centroids(((0.5, 0.5), (1.0, 0.0), (0.0, 0.0)), axes=("x", "y"))
    assert tri_a.assign_niche((0.5, 0.0)) == 0
    assert tri_b.assign_niche((0.5, 0.0)) == 0


# ---------------------------------------------------------------------------
# 2. Bounded Covariance Over 550+ Iterations & CMA-MAE Soft Thresholds
# ---------------------------------------------------------------------------


def test_cmame_scheduler_bounded_covariance_570_iterations() -> None:
    arch_cfg = CVTArchiveConfig(
        axes=_make_axes(4),
        n_niches=24,
        seed=7,
        n_samples=384,
        max_lloyd_iters=20,
        alpha=0.1,
        f_min=0.0,
    )
    archive = CVTArchive(arch_cfg)
    emit_cfg = EmitterConfig(
        batch_size=6,
        sigma_init=0.2,
        sigma_min=1e-3,
        sigma_max=0.8,
        learning_rate=0.25,
        alpha=0.1,
        seed=11,
    )
    emitters = [
        ImprovementEmitter(dim=4, config=EmitterConfig(**{**emit_cfg.__dict__, "seed": 11})),
        OptimizingEmitter(dim=4, config=EmitterConfig(**{**emit_cfg.__dict__, "seed": 22})),
        RandomDirectionEmitter(dim=4, config=EmitterConfig(**{**emit_cfg.__dict__, "seed": 33})),
    ]
    scheduler = CMAMEScheduler(archive, config=emit_cfg, emitters=emitters)

    total_steps = 570  # 190 steps per emitter (> 550 total iterations)
    step_counter = 0

    def eval_fn(desc: tuple[float, ...]) -> float:
        nonlocal step_counter
        step_counter += 1
        # Deliberately spiky / multi-modal objective to stress covariance adaptation.
        base = math.sin(desc[0] * math.pi * 3.0) + math.cos(desc[1] * math.pi * 5.0)
        spike = 50.0 if (step_counter % 29 == 0) else 0.0
        penalty = -20.0 * sum((v - 0.5) ** 2 for v in desc[2:])
        return 25.0 + base * 5.0 + spike + penalty

    seen_emitters: dict[str, int] = {}
    for i in range(total_steps):
        res = scheduler.step(eval_fn, id_prefix=f"s{i}")
        seen_emitters[res.emitter_name] = seen_emitters.get(res.emitter_name, 0) + 1

        assert math.isfinite(res.sigma)
        assert emit_cfg.sigma_min <= res.sigma <= emit_cfg.sigma_max
        assert len(res.cov_diag) == 4
        for cov_val in res.cov_diag:
            assert math.isfinite(cov_val)
            assert emit_cfg.sigma_min <= cov_val <= emit_cfg.sigma_max
        assert emit_cfg.sigma_min <= res.cov_min <= res.cov_max <= emit_cfg.sigma_max

    assert len(seen_emitters) == 3
    assert sum(seen_emitters.values()) == total_steps
    for count in seen_emitters.values():
        assert count >= 190

    for em in emitters:
        assert math.isfinite(em.sigma)
        assert emit_cfg.sigma_min <= em.sigma <= emit_cfg.sigma_max
        for cov_val in em.cov_diag:
            assert math.isfinite(cov_val)
            assert emit_cfg.sigma_min <= cov_val <= emit_cfg.sigma_max

    assert len(archive) > 0


def test_cmamae_soft_threshold_adaptation_formula() -> None:
    alpha = 0.25
    f_min = 0.0
    archive = _make_archive_with_centroids(
        ((0.2, 0.2), (0.8, 0.8)),
        axes=("x", "y"),
        alpha=alpha,
        f_min=f_min,
    )
    desc = (0.2, 0.2)

    # First insert: f = 1.0 -> t_e = 0.75 * 0.0 + 0.25 * 1.0 = 0.25
    r1 = archive.mint_receipt(candidate_id="c1", descriptor=desc, fitness=1.0)
    res1 = archive.insert(candidate_id="c1", descriptor=desc, fitness=1.0, receipt=r1)
    assert res1.accepted is True
    assert res1.niche_id == 0
    assert math.isclose(res1.threshold_before, 0.0, abs_tol=1e-12)
    assert math.isclose(res1.threshold_after, 0.25, abs_tol=1e-12)
    assert math.isclose(archive.thresholds[0], 0.25, abs_tol=1e-12)

    # Second insert: f = 2.0 -> t_e = 0.75 * 0.25 + 0.25 * 2.0 = 0.6875
    r2 = archive.mint_receipt(candidate_id="c2", descriptor=desc, fitness=2.0)
    res2 = archive.insert(candidate_id="c2", descriptor=desc, fitness=2.0, receipt=r2)
    assert res2.accepted is True
    assert math.isclose(res2.threshold_before, 0.25, abs_tol=1e-12)
    assert math.isclose(res2.threshold_after, 0.6875, abs_tol=1e-12)
    assert math.isclose(archive.thresholds[0], 0.6875, abs_tol=1e-12)

    # Third insert below current soft threshold (0.5 < 0.6875) must be rejected without moving threshold.
    r3 = archive.mint_receipt(candidate_id="c3", descriptor=desc, fitness=0.5)
    res3 = archive.insert(candidate_id="c3", descriptor=desc, fitness=0.5, receipt=r3)
    assert res3.accepted is False
    assert math.isclose(archive.thresholds[0], 0.6875, abs_tol=1e-12)


# ---------------------------------------------------------------------------
# 3. Concurrent Archive Linearizability
# ---------------------------------------------------------------------------


def test_concurrent_insert_atomic_linearizability(tmp_path: Path) -> None:
    archive_path = tmp_path / ".ops" / "cvt_map_elites_archive.json"
    journal_path = tmp_path / ".ops" / "cvt_map_elites_journal.jsonl"
    cfg = CVTArchiveConfig(
        axes=("x", "y"),
        n_niches=12,
        seed=42,
        n_samples=256,
        max_lloyd_iters=20,
        alpha=0.05,
        f_min=0.0,
        archive_path=archive_path,
        journal_path=journal_path,
    )
    seed_archive = CVTArchive(cfg)
    seed_archive.save(archive_path)

    n_threads = 8
    per_thread = 25  # 200 total signed candidates
    barrier = threading.Barrier(n_threads)
    lock = threading.Lock()
    errors: list[BaseException] = []
    accepted_total = 0
    best_by_niche: dict[int, float] = {}

    def worker(tid: int) -> None:
        nonlocal accepted_total
        local_arch = CVTArchive.load(archive_path)
        local_accepted = 0
        local_best: dict[int, float] = {}
        try:
            barrier.wait(timeout=15.0)
            for idx in range(per_thread):
                cid = f"t{tid}_c{idx}"
                # Spread points across all niches while ensuring real cross-thread contention.
                x = ((tid * 7 + idx * 13) % 100) / 100.0
                y = ((tid * 19 + idx * 11) % 100) / 100.0
                desc = (x, y)
                fitness = 1.0 + tid * 0.5 + idx * 1.0
                niche_id = local_arch.assign_niche(desc)
                receipt = local_arch.mint_receipt(
                    candidate_id=cid, descriptor=desc, fitness=fitness
                )
                res = local_arch.insert_atomic(
                    candidate_id=cid,
                    descriptor=desc,
                    fitness=fitness,
                    receipt=receipt,
                )
                if res.accepted:
                    local_accepted += 1
                    prev = local_best.get(niche_id)
                    if prev is None or fitness > prev:
                        local_best[niche_id] = fitness
        except BaseException as exc:  # pragma: no cover - captured for assertion
            with lock:
                errors.append(exc)
        finally:
            with lock:
                accepted_total += local_accepted
                for nid, fit in local_best.items():
                    prev = best_by_niche.get(nid)
                    if prev is None or fit > prev:
                        best_by_niche[nid] = fit

    threads = [threading.Thread(target=worker, args=(t,), name=f"cvt-w{t}") for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60.0)
        assert not t.is_alive(), f"Thread {t.name} timed out"

    assert errors == [], f"Concurrent insert_atomic raised errors: {errors!r}"
    assert accepted_total > 0

    # Reload from disk and verify zero lost updates and valid receipts.
    reloaded = CVTArchive.load(archive_path)
    assert reloaded.centroid_version == seed_archive.centroid_version
    assert set(best_by_niche.keys()).issubset(set(reloaded.elites.keys()))
    for nid, expected_best in best_by_niche.items():
        elite = reloaded.elites[nid]
        assert elite.fitness >= expected_best - 1e-12
        assert verify_admission_receipt(
            elite.receipt,
            candidate_id=elite.candidate_id,
            centroid_version=elite.centroid_version,
            descriptor_digest=elite.descriptor_digest,
            fitness=elite.fitness,
        )

    # Verify journal has zero corruption, matches accepted_total, and every receipt verifies.
    assert journal_path.is_file()
    journal_lines = [ln for ln in journal_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(journal_lines) == accepted_total
    for raw_line in journal_lines:
        rec = json.loads(raw_line)
        assert isinstance(rec, dict)
        receipt = AdmissionReceipt.from_dict(rec["receipt"])
        assert verify_admission_receipt(
            receipt,
            candidate_id=rec["candidate_id"],
            centroid_version=rec["centroid_version"],
            descriptor_digest=rec["descriptor_digest"],
            fitness=float(rec["fitness"]),
        )


# ---------------------------------------------------------------------------
# 4. Frozen Centroid Versioning & Signed Admission Receipt Gate
# ---------------------------------------------------------------------------


def test_admission_gate_fails_closed_on_unsigned_tampered_and_version_mismatch(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / ".ops" / "cvt_map_elites_archive.json"
    journal_path = tmp_path / ".ops" / "cvt_map_elites_journal.jsonl"
    arch = CVTArchive(
        CVTArchiveConfig(
            axes=("x", "y"),
            n_niches=4,
            seed=101,
            n_samples=256,
            archive_path=archive_path,
            journal_path=journal_path,
        )
    )
    other_arch = CVTArchive(
        CVTArchiveConfig(axes=("x", "y"), n_niches=4, seed=202, n_samples=256)
    )
    assert arch.centroid_version != other_arch.centroid_version

    desc = (0.3, 0.7)
    fitness = 0.8
    valid_receipt = arch.mint_receipt(candidate_id="cand_ok", descriptor=desc, fitness=fitness)

    # Missing receipt (None) -> UnsignedAdmissionError
    with pytest.raises(UnsignedAdmissionError):
        arch.insert(candidate_id="cand_none", descriptor=desc, fitness=fitness, receipt=None)  # type: ignore[arg-type]

    # Wrong receipt type -> UnsignedAdmissionError
    for bad_receipt in (valid_receipt.to_dict(), "not-a-receipt", 12345):
        with pytest.raises(UnsignedAdmissionError):
            arch.insert(
                candidate_id="cand_ok",
                descriptor=desc,
                fitness=fitness,
                receipt=bad_receipt,  # type: ignore[arg-type]
            )

    # Tampered signature -> UnsignedAdmissionError
    sig = valid_receipt.signature
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    tampered_sig = AdmissionReceipt(
        candidate_id=valid_receipt.candidate_id,
        centroid_version=valid_receipt.centroid_version,
        descriptor_digest=valid_receipt.descriptor_digest,
        fitness=valid_receipt.fitness,
        signature=flipped,
        issued_utc=valid_receipt.issued_utc,
        key_id=valid_receipt.key_id,
    )
    with pytest.raises(UnsignedAdmissionError):
        arch.insert(candidate_id="cand_ok", descriptor=desc, fitness=fitness, receipt=tampered_sig)

    # Tampered fitness -> UnsignedAdmissionError
    with pytest.raises(UnsignedAdmissionError):
        arch.insert(candidate_id="cand_ok", descriptor=desc, fitness=fitness + 0.5, receipt=valid_receipt)

    # Tampered descriptor -> UnsignedAdmissionError
    with pytest.raises(UnsignedAdmissionError):
        arch.insert(candidate_id="cand_ok", descriptor=(0.9, 0.1), fitness=fitness, receipt=valid_receipt)

    # Tampered candidate_id -> UnsignedAdmissionError
    with pytest.raises(UnsignedAdmissionError):
        arch.insert(candidate_id="cand_evil", descriptor=desc, fitness=fitness, receipt=valid_receipt)

    # Mismatched centroid_version argument -> CentroidVersionError
    with pytest.raises(CentroidVersionError):
        arch.insert(
            candidate_id="cand_ok",
            descriptor=desc,
            fitness=fitness,
            receipt=valid_receipt,
            centroid_version="0" * 64,
        )

    # Receipt minted from a different centroid_version -> CentroidVersionError
    foreign_receipt = create_admission_receipt(
        candidate_id="cand_ok",
        centroid_version=other_arch.centroid_version,
        descriptor_digest=arch.descriptor_digest(desc),
        fitness=fitness,
    )
    with pytest.raises(CentroidVersionError):
        arch.insert(
            candidate_id="cand_ok",
            descriptor=desc,
            fitness=fitness,
            receipt=foreign_receipt,
        )

    # insert_atomic must also fail closed on bad signature and bad centroid_version.
    with pytest.raises(UnsignedAdmissionError):
        arch.insert_atomic(
            candidate_id="cand_ok", descriptor=desc, fitness=fitness, receipt=tampered_sig
        )
    with pytest.raises(CentroidVersionError):
        arch.insert_atomic(
            candidate_id="cand_ok", descriptor=desc, fitness=fitness, receipt=foreign_receipt
        )

    # Archive must remain completely untouched after all rejected attempts.
    assert len(arch) == 0


# ---------------------------------------------------------------------------
# 5. Real Consumer Wiring: update_archive_from_outcomes
# ---------------------------------------------------------------------------


def test_update_archive_from_outcomes_wires_cvt_and_ledger(tmp_path: Path) -> None:
    outcomes = [
        {
            "candidate_id": "strat_fast",
            "fitness": 0.85,
            "latency_ms": 120.0,
            "tokens_used": 800,
            "complexity": 2,
            "reuse_count": 4,
            "tokens_saved_est": 500,
            "ms_saved": 80.0,
            "ok": True,
        },
        {
            "candidate_id": "strat_thorough",
            "fitness": 0.96,
            "latency_ms": 1800.0,
            "tokens_used": 6000,
            "complexity": 8,
            "reuse_count": 7,
            "tokens_saved_est": 1200,
            "ms_saved": 250.0,
            "ok": True,
        },
        {
            "candidate_id": "strat_failed",
            "fitness": 99.0,
            "ok": False,
        },
    ]

    result = update_archive_from_outcomes(
        tmp_path,
        outcomes=outcomes,
        execution_id="exec-f2-001",
        emit_ledger=True,
    )

    # Existing MAP-Elites return keys must remain intact.
    for key in (
        "organ",
        "inserted",
        "displaced",
        "total_elites",
        "archive_path",
        "top_elites",
        "tokens_saved_est",
        "ms_saved",
        "effective",
    ):
        assert key in result, f"Missing legacy return key: {key}"
    assert result["organ"] == "map_elites"
    assert result["inserted"] >= 1
    assert result["total_elites"] >= 1
    assert result["effective"] is True
    assert Path(result["archive_path"]).is_file()

    # New CVT return keys must be present and accurate.
    for key in ("cvt_inserted", "cvt_total_elites", "cvt_archive_path", "cvt_centroid_version"):
        assert key in result, f"Missing CVT return key: {key}"
    assert result["cvt_inserted"] >= 1
    assert result["cvt_total_elites"] >= 1

    cvt_archive_path = Path(result["cvt_archive_path"])
    expected_cvt_path = tmp_path / DEFAULT_CVT_ARCHIVE_PATH
    expected_journal_path = tmp_path / DEFAULT_CVT_JOURNAL_PATH
    assert cvt_archive_path == expected_cvt_path
    assert expected_cvt_path.is_file()
    assert expected_journal_path.is_file()

    # Reload CVT archive and verify every elite's signed receipt.
    reloaded = CVTArchive.load(expected_cvt_path)
    assert len(reloaded) == result["cvt_total_elites"]
    assert reloaded.centroid_version == result["cvt_centroid_version"]
    assert "strat_failed" not in {e.candidate_id for e in reloaded.elites.values()}
    for elite in reloaded.elites.values():
        assert verify_admission_receipt(
            elite.receipt,
            candidate_id=elite.candidate_id,
            centroid_version=elite.centroid_version,
            descriptor_digest=elite.descriptor_digest,
            fitness=elite.fitness,
        )

    # Verify CVT journal parses cleanly and contains valid signed receipts.
    journal_lines = [
        ln for ln in expected_journal_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(journal_lines) == result["cvt_inserted"]
    for raw_line in journal_lines:
        rec = json.loads(raw_line)
        receipt = AdmissionReceipt.from_dict(rec["receipt"])
        assert verify_admission_receipt(
            receipt,
            candidate_id=rec["candidate_id"],
            centroid_version=rec["centroid_version"],
            descriptor_digest=rec["descriptor_digest"],
            fitness=float(rec["fitness"]),
        )

    # Verify capability_ledger.jsonl recorded the CVT activation contract & effect.
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    cvt_event = _find_cvt_ledger_event(ledger_path)
    assert cvt_event is not None, "Expected CVT event in capability_ledger.jsonl"
    assert cvt_event.get("provenance") == "live_execution"

    dc, de = _extract_contract_and_effect(cvt_event)
    assert dc.get("schema_version") == DECISION_CONTRACT_SCHEMA
    assert dc.get("identified_consumer") == "map_elites.runtime.update_archive_from_outcomes"
    assert de.get("schema_version") == DECISION_EFFECT_SCHEMA
    delta = de.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert delta.get("changed") is True
    assert delta.get("before") != delta.get("after")
