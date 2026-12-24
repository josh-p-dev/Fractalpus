"""Unit, property, and multi-process contention tests for blackboard δ-CRDT & cycle checks."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import copy
from pathlib import Path
import random

import pytest

from fractalpus.blackboard_g1 import (
    BlackboardEntry,
    CausalGraveyard,
    CausalScar,
    DeltaCRDTState,
    LWWRegister,
    ORSet,
    PNCounter,
    StigmergicBlackboard,
)


def _crdt_worker(args: tuple[str, str, int]) -> int:
    path_str, node_id, count = args
    path = Path(path_str)
    for i in range(count):
        def _mutate(state: DeltaCRDTState, idx: int = i) -> None:
            ctr = state.counters.setdefault("hits", PNCounter())
            ctr.increment(node_id, 1)
            orset = state.sets.setdefault("items", ORSet())
            orset.add(f"{node_id}:{idx}", node_id)
            reg = state.registers.setdefault(f"last_{node_id}", LWWRegister())
            reg.set(idx, float(idx + 1), node_id)

        DeltaCRDTState.transact(path, _mutate, timeout_s=30.0)
    return count


def _bb_worker(args: tuple[str, str, int]) -> int:
    path_str, author_id, count = args
    bb = StigmergicBlackboard(path=Path(path_str))
    for i in range(count):
        bb.publish(
            BlackboardEntry(
                artifact_id=f"{author_id}:{i}",
                kind="hypothesis",
                author_id=author_id,
                summary=f"signal {author_id} {i}",
                salience=0.5,
                created_at=float(1000 + i),
                ttl_seconds=3600.0,
                scope_tags=("stress",),
            )
        )
    return count


# ---------------------------------------------------------------------------
# 1. CausalGraveyard caused_by cycle detection & diamond DAG acceptance
# ---------------------------------------------------------------------------


class TestCausalGraveyardCausedByCycles:
    def test_self_cycle_via_caused_by_rejected_without_mutation(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="base", signature="b", summary="base", valid_at=1.0))
        snapshot = copy.deepcopy(gy._scars)

        with pytest.raises(ValueError, match="cycle"):
            gy.record_scar(
                CausalScar(
                    scar_id="self_c",
                    signature="sc",
                    summary="self caused_by",
                    valid_at=2.0,
                    caused_by=("self_c",),
                )
            )
        assert gy._scars == snapshot

    def test_two_cycle_via_caused_by_rejected_without_mutation(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="a", signature="sa", summary="a", valid_at=1.0))
        gy.record_scar(
            CausalScar(scar_id="b", signature="sb", summary="b", valid_at=2.0, caused_by=("a",))
        )
        snapshot = copy.deepcopy(gy._scars)

        with pytest.raises(ValueError, match="cycle"):
            gy.record_scar(
                CausalScar(scar_id="a", signature="sa2", summary="a_cyc", valid_at=1.0, caused_by=("b",))
            )
        assert gy._scars == snapshot

    def test_three_cycle_mixing_parent_and_caused_by_rejected(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="n1", signature="s1", summary="n1", valid_at=1.0))
        gy.record_scar(
            CausalScar(scar_id="n2", signature="s2", summary="n2", valid_at=2.0, parent_scar_id="n1")
        )
        gy.record_scar(
            CausalScar(scar_id="n3", signature="s3", summary="n3", valid_at=3.0, caused_by=("n2",))
        )
        snapshot = copy.deepcopy(gy._scars)

        with pytest.raises(ValueError, match="cycle"):
            gy.record_scar(
                CausalScar(
                    scar_id="n1",
                    signature="s1_cyc",
                    summary="close 3-cycle",
                    valid_at=1.0,
                    caused_by=("n3",),
                )
            )
        assert gy._scars == snapshot

    def test_valid_diamond_dag_accepted(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="root", signature="r", summary="root", valid_at=1.0))
        gy.record_scar(
            CausalScar(scar_id="left", signature="l", summary="left", valid_at=2.0, parent_scar_id="root")
        )
        gy.record_scar(
            CausalScar(scar_id="right", signature="rg", summary="right", valid_at=2.0, caused_by=("root",))
        )
        # Shared ancestor reached via both parent_scar_id and caused_by paths
        gy.record_scar(
            CausalScar(
                scar_id="join",
                signature="j",
                summary="join",
                valid_at=3.0,
                parent_scar_id="left",
                caused_by=("right", "root"),
            )
        )
        assert set(gy._scars.keys()) == {"root", "left", "right", "join"}


# ---------------------------------------------------------------------------
# 2. δ-CRDT Semilattice Laws (1,000 random batch reorderings)
# ---------------------------------------------------------------------------


def _reg_snapshot(reg: LWWRegister) -> tuple[object, float, str]:
    return (reg.value, reg.timestamp, reg.node_id)


def _orset_snapshot(orset: ORSet) -> tuple[frozenset[object], frozenset[tuple[str, int]]]:
    return (frozenset(orset.elements()), frozenset(orset._tombstones))


def _ctr_snapshot(ctr: PNCounter) -> tuple[int, dict[str, int], dict[str, int]]:
    return (ctr.value, dict(ctr._pos), dict(ctr._neg))


def _state_snapshot(
    state: DeltaCRDTState,
) -> tuple[
    dict[str, tuple[object, float, str]],
    dict[str, tuple[frozenset[object], frozenset[tuple[str, int]]]],
    dict[str, tuple[int, dict[str, int], dict[str, int]]],
]:
    return (
        {k: _reg_snapshot(v) for k, v in sorted(state.registers.items())},
        {k: _orset_snapshot(v) for k, v in sorted(state.sets.items())},
        {k: _ctr_snapshot(v) for k, v in sorted(state.counters.items())},
    )


def _merge_sequence_states(batches: list[DeltaCRDTState]) -> DeltaCRDTState:
    acc = DeltaCRDTState()
    for batch in batches:
        acc.merge(copy.deepcopy(batch))
    return acc


class TestDeltaCRDTSemilatticeLaws:
    def test_lww_orset_pncounter_delta_and_add_wins(self) -> None:
        # LWWRegister basic ordering and delta
        r = LWWRegister()
        assert r.set("old", 1.0, "a") is True
        assert r.set("stale", 0.5, "z") is False
        assert r.set("tie_win", 1.0, "b") is True
        assert r.value == "tie_win"
        rd = r.delta()
        assert rd.value == "tie_win"

        # ORSet add-wins on concurrent add/remove
        s1 = ORSet()
        s2 = ORSet()
        s1.add("x", "n1", dot=1)
        s2.merge(copy.deepcopy(s1))
        s1.remove("x")  # removes only (n1, 1)
        s2.add("x", "n2", dot=1)  # concurrent add (n2, 1)
        s1.merge(s2)
        s2.merge(copy.deepcopy(s1))
        assert s1.elements() == {"x"}
        assert s2.elements() == {"x"}

        # PNCounter delta merge
        c = PNCounter()
        c.increment("n1", 5)
        c.decrement("n2", 2)
        assert c.value == 3
        cd = c.delta()
        c2 = PNCounter()
        c2.merge(cd)
        assert c2.value == 3

        # JSON round-trip
        st = DeltaCRDTState(
            registers={"r": r},
            sets={"s": s1},
            counters={"c": c},
        )
        restored = DeltaCRDTState.from_dict(st.to_dict())
        assert _state_snapshot(restored) == _state_snapshot(st)

    def test_1000_random_delta_batch_reorderings(self) -> None:
        rng = random.Random(42)
        nodes = ("node_a", "node_b", "node_c", "node_d")
        elems = ("alpha", "beta", "gamma", "delta", "eps")

        # Generate a batch of independent δ-updates across all 3 CRDT types
        def _make_batch(seed_idx: int) -> DeltaCRDTState:
            st = DeltaCRDTState()
            nid = nodes[seed_idx % len(nodes)]
            reg = LWWRegister()
            reg.set(f"v_{seed_idx}", float(rng.randint(1, 20)), nid)
            st.registers["k1"] = reg

            reg2 = LWWRegister()
            reg2.set(rng.randint(0, 100), float(rng.randint(1, 20)), rng.choice(nodes))
            st.registers["k2"] = reg2

            orset = ORSet()
            elem = rng.choice(elems)
            orset.add(elem, nid, dot=seed_idx + 1)
            if seed_idx > 0 and rng.random() < 0.35:
                orset.remove(elem)
            st.sets["s1"] = orset

            ctr = PNCounter()
            if rng.random() < 0.6:
                ctr.increment(nid, rng.randint(1, 5))
            else:
                ctr.decrement(nid, rng.randint(1, 5))
            st.counters["c1"] = ctr
            return st

        batches = [_make_batch(i) for i in range(12)]
        baseline = _merge_sequence_states(batches)
        baseline_snap = _state_snapshot(baseline)

        # 1,000 random reorderings verify commutativity + associativity + idempotence
        for _ in range(1000):
            perm = list(batches)
            rng.shuffle(perm)
            reordered = _merge_sequence_states(perm)
            assert _state_snapshot(reordered) == baseline_snap

            # Verify idempotence (merging the same batch twice changes nothing)
            dup = copy.deepcopy(reordered)
            dup.merge(copy.deepcopy(perm[0]))
            dup.merge(copy.deepcopy(baseline))
            assert _state_snapshot(dup) == baseline_snap

        # Explicit associativity check on 3 disjoint deltas
        a, b, c = batches[0], batches[1], batches[2]
        left = DeltaCRDTState()
        left.merge(copy.deepcopy(a))
        left.merge(copy.deepcopy(b))
        left.merge(copy.deepcopy(c))

        bc = DeltaCRDTState()
        bc.merge(copy.deepcopy(b))
        bc.merge(copy.deepcopy(c))
        right = DeltaCRDTState()
        right.merge(copy.deepcopy(a))
        right.merge(bc)
        assert _state_snapshot(left) == _state_snapshot(right)


# ---------------------------------------------------------------------------
# 3. Multi-process 0-lost-update stress tests
# ---------------------------------------------------------------------------


class TestMultiProcessZeroLostUpdates:
    def test_delta_crdt_transact_multiprocess(self, tmp_path: Path) -> None:
        state_path = tmp_path / "crdt_state.json"
        workers = 4
        per_worker = 15
        tasks = [
            (str(state_path), f"proc_{w}", per_worker) for w in range(workers)
        ]

        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_crdt_worker, tasks))

        assert sum(results) == workers * per_worker
        loaded = DeltaCRDTState.load(state_path)
        assert loaded.counters["hits"].value == workers * per_worker
        expected_items = {
            f"proc_{w}:{i}" for w in range(workers) for i in range(per_worker)
        }
        assert loaded.sets["items"].elements() == expected_items
        for w in range(workers):
            assert loaded.registers[f"last_proc_{w}"].value == per_worker - 1

    def test_blackboard_publish_multiprocess(self, tmp_path: Path) -> None:
        bb_path = tmp_path / "blackboard_mp.json"
        workers = 4
        per_worker = 15
        tasks = [
            (str(bb_path), f"writer_{w}", per_worker) for w in range(workers)
        ]

        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_bb_worker, tasks))

        assert sum(results) == workers * per_worker
        loaded = StigmergicBlackboard.load(bb_path)
        expected_ids = {
            f"writer_{w}:{i}" for w in range(workers) for i in range(per_worker)
        }
        assert set(loaded._entries.keys()) == expected_ids
