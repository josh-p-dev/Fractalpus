"""Behavioral tests for Letta-style sleep briefings, FadeMem decay, and MemoRAG clue index."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
import statistics
import time

import pytest

from fractalpus.context_membrane.sleep_briefing_fademem import (
    DEFAULT_BRIEFING_MAX_BYTES,
    DEFAULT_RETENTION_THRESHOLD,
    DEFAULT_STABILITY_SECONDS,
    MAX_BRIEFING_MAX_BYTES,
    REINFORCEMENT_FACTOR,
    SCHEMA_VERSION as SLEEP_SCHEMA_VERSION,
    VALID_PRIORITIES,
    AdaptiveScar,
    DomainBriefingPack,
    FadeMemScarManager,
    FadeMemSelection,
    JevProvenanceReceipt,
    SleepBriefingStore,
)
from fractalpus.stigmergic_board.memorag_clue_index import (
    DEFAULT_CLUE_HEADER_MAX_BYTES,
    DEFAULT_CLUE_TTL_SECONDS,
    SCHEMA_VERSION as MEMORAG_SCHEMA_VERSION,
    DeadEndClue,
    MemoRAGClueHeader,
    MemoRAGClueIndex,
)
from fractalpus.stigmergic_board.privacy import LeakageError, sanitize_public_text


# Synthetic hygiene-safe fixtures built via concatenation so secret scanners never flag literals.
def _fake_win_user_path() -> str:
    return "C:\\" + "Users\\" + "alice_dev\\secrets\\token.txt"


def _fake_posix_home_path() -> str:
    return "/ho" + "me/" + "alice_dev/workspace/config.toml"


def _fake_macos_user_path() -> str:
    return "/Use" + "rs/" + "alice_dev/workspace/config.toml"


def _fake_sk_token() -> str:
    return "sk-" + "test" + "0" * 24


def _fake_ghp_token() -> str:
    return "ghp_" + "A" * 24


def _fake_ops_posix_ref() -> str:
    return "Read internal state from " + ".ops/" + "ledger/private.jsonl"


def _fake_ops_win_ref() -> str:
    return "Read internal state from " + ".ops\\" + "ledger\\private.jsonl"


# ---------------------------------------------------------------------------
# 1. Sleep-time briefing compilation (Letta-style S(c) -> c')
# ---------------------------------------------------------------------------


def test_sleep_briefing_constants_and_default_pack_cap() -> None:
    assert SLEEP_SCHEMA_VERSION == "1.0"
    assert DEFAULT_BRIEFING_MAX_BYTES == 1536
    assert MAX_BRIEFING_MAX_BYTES == 4096
    assert DEFAULT_STABILITY_SECONDS == 86400.0
    assert REINFORCEMENT_FACTOR == 1.8
    assert DEFAULT_RETENTION_THRESHOLD == 0.2
    assert VALID_PRIORITIES == ("P0", "P1", "P2", "P3")

    now = 1_700_000_000.0
    store = SleepBriefingStore(ops_dir=None)
    huge_invariants = [f"INV-{i}: Always preserve strict boundary contract #{i} " + ("alpha " * 12) for i in range(40)]
    huge_scars = [
        AdaptiveScar.create(
            scar_id=f"scar-{i:02d}",
            summary=f"Avoid regression pattern #{i}: " + ("beta " * 18),
            file_glob=f"fractalpus/mod_{i}.py",
            priority="P0" if i < 2 else ("P1" if i < 5 else "P2"),
            now=now,
            domain="context_membrane",
        )
        for i in range(25)
    ]
    huge_notes = [f"Note {i}: supplemental diagnostic context " + ("gamma " * 20) for i in range(40)]

    pack = store.compile_domain(
        "context_membrane",
        invariants=huge_invariants,
        scars=huge_scars,
        notes=huge_notes,
        now=now,
    )

    assert isinstance(pack, DomainBriefingPack)
    encoded = pack.content.encode("utf-8")
    assert pack.max_bytes == DEFAULT_BRIEFING_MAX_BYTES
    assert pack.byte_size == len(encoded)
    assert pack.byte_size <= 1536
    assert pack.content_sha256 == hashlib.sha256(encoded).hexdigest()
    assert pack.compiled_at == pytest.approx(now)
    assert "INV-0" in pack.content
    assert len(pack.invariants) > 0

    round_tripped = DomainBriefingPack.from_dict(pack.to_dict())
    assert round_tripped == pack

    # With concise invariants, active P0/P1 scars are prioritized ahead of P2 scars and huge notes.
    prioritized_pack = store.compile_domain(
        "context_membrane_priority",
        invariants=("INV-0: Strict boundary contract",),
        scars=huge_scars,
        notes=huge_notes,
        now=now,
    )
    assert prioritized_pack.byte_size == len(prioritized_pack.content.encode("utf-8")) <= 1536
    assert prioritized_pack.invariants == ("INV-0: Strict boundary contract",)
    assert "scar-00" in prioritized_pack.included_scar_ids
    assert "scar-01" in prioritized_pack.included_scar_ids
    assert "scar-24" not in prioritized_pack.included_scar_ids


def test_sleep_briefing_configurable_max_bytes_bounds_and_utf8_safety() -> None:
    now = 1_700_000_000.0
    store = SleepBriefingStore(ops_dir=None, max_bytes=MAX_BRIEFING_MAX_BYTES)
    unicode_notes = [f"Nota {i}: vérification UTF-8 日本語テスト 🚀 " * 6 for i in range(30)]

    pack_4k = store.compile_domain("unicode_domain", notes=unicode_notes, max_bytes=4096, now=now)
    encoded_4k = pack_4k.content.encode("utf-8")
    assert pack_4k.max_bytes == 4096
    assert pack_4k.byte_size == len(encoded_4k) <= 4096
    assert encoded_4k.decode("utf-8") == pack_4k.content

    pack_small = store.compile_domain("unicode_small", notes=unicode_notes, max_bytes=256, now=now)
    encoded_small = pack_small.content.encode("utf-8")
    assert pack_small.byte_size == len(encoded_small) <= 256
    assert encoded_small.decode("utf-8") == pack_small.content

    with pytest.raises(ValueError):
        SleepBriefingStore(ops_dir=None, max_bytes=127)
    with pytest.raises(ValueError):
        SleepBriefingStore(ops_dir=None, max_bytes=4097)
    with pytest.raises(ValueError):
        store.compile_domain("bad_low", notes=("ok",), max_bytes=64, now=now)
    with pytest.raises(ValueError):
        store.compile_domain("bad_high", notes=("ok",), max_bytes=4097, now=now)


def test_sleep_briefing_cached_lookup_is_sub_2ms() -> None:
    now = 1_700_000_000.0
    store = SleepBriefingStore(ops_dir=None)
    for idx in range(25):
        store.compile_domain(
            f"subsystem_{idx}",
            invariants=(f"Invariant {idx}: pure stdlib only",),
            notes=(f"Compact note for subsystem {idx}",),
            now=now,
        )

    assert store.get("missing_subsystem") is None
    # Warm single lookup then measure median and max across repeated hits.
    warm = store.get("subsystem_12")
    assert warm is not None and warm.domain == "subsystem_12"

    samples_ms: list[float] = []
    for i in range(250):
        t0 = time.perf_counter()
        hit = store.get(f"subsystem_{i % 25}")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert hit is not None
        samples_ms.append(elapsed_ms)

    median_ms = statistics.median(samples_ms)
    assert median_ms < 2.0
    assert sorted(samples_ms)[int(len(samples_ms) * 0.95)] < 2.0


@pytest.mark.parametrize(
    "bad_text",
    [
        _fake_win_user_path(),
        _fake_posix_home_path(),
        _fake_macos_user_path(),
        _fake_sk_token(),
        _fake_ghp_token(),
        _fake_ops_posix_ref(),
        _fake_ops_win_ref(),
    ],
)
def test_sleep_briefing_and_scar_reject_leakage(bad_text: str) -> None:
    store = SleepBriefingStore(ops_dir=None)
    with pytest.raises(LeakageError):
        store.compile_domain("clean_domain", invariants=(bad_text,))
    with pytest.raises(LeakageError):
        store.compile_domain("clean_domain", notes=(bad_text,))
    with pytest.raises(LeakageError):
        AdaptiveScar.create(
            scar_id="leak-check",
            summary=bad_text,
            file_glob="fractalpus/context_membrane/*.py",
        )


def test_sleep_briefing_domain_rejects_leakage() -> None:
    store = SleepBriefingStore(ops_dir=None)
    with pytest.raises(LeakageError):
        store.compile_domain(_fake_ops_posix_ref(), notes=("safe",))
    with pytest.raises(LeakageError):
        store.compile_domain(_fake_win_user_path(), notes=("safe",))


def test_jev_provenance_honesty_and_reject_fabricated_live_receipt() -> None:
    store = SleepBriefingStore(ops_dir=None)
    pack = store.compile_domain("jev_check", invariants=("Always verify live receipts",), now=100.0)
    receipt = pack.jev_receipt
    assert isinstance(receipt, JevProvenanceReceipt)
    assert receipt.model == "jev-1.16.0"
    assert receipt.mode == "deterministic_offline"
    assert receipt.live_verified is False

    # Valid hosted receipt requires both mode="hosted_jev" and non-empty receipt_id.
    valid_hosted = JevProvenanceReceipt(
        model="jev-1.16.0",
        mode="hosted_jev",
        live_verified=True,
        receipt_id="jev-rcpt-001",
        input_tokens=120,
        output_tokens=48,
        estimated_cost_usd=0.0005,
    )
    assert JevProvenanceReceipt.from_dict(valid_hosted.to_dict()) == valid_hosted

    # Fabricated live receipts MUST be rejected.
    with pytest.raises(ValueError):
        JevProvenanceReceipt(mode="deterministic_offline", live_verified=True, receipt_id="rcpt-fake")
    with pytest.raises(ValueError):
        JevProvenanceReceipt(mode="hosted_jev", live_verified=True, receipt_id=None)
    with pytest.raises(ValueError):
        JevProvenanceReceipt(mode="hosted_jev", live_verified=True, receipt_id="")


def test_sleep_briefing_persistence_reloads_from_explicit_ops_dir(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ops_dir = tmp_path / "explicit_ops"
    store1 = SleepBriefingStore(ops_dir=ops_dir)
    scar = AdaptiveScar.create(
        scar_id="persist-scar-1",
        summary="Keep SQLite connections closed on teardown",
        file_glob="fractalpus/stigmergic_board/*.py",
        priority="P1",
        domain="stigmergy",
        now=now,
    )
    packs = store1.precompute_from_scars([scar], now=now, persist=True)
    assert "stigmergy" in packs
    written = list((ops_dir / "sleep_briefings").glob("*.json"))
    assert len(written) == 1

    store2 = SleepBriefingStore(ops_dir=ops_dir)
    reloaded = store2.get("stigmergy")
    assert reloaded is not None
    assert reloaded == packs["stigmergy"]
    assert reloaded.content_sha256 == packs["stigmergy"].content_sha256

    compiled_all = store2.compile_all(
        {
            "alpha": {"invariants": ("Alpha invariant",), "notes": ("Alpha note",)},
            "beta": {"invariants": ("Beta invariant",)},
        },
        now=now + 10.0,
        persist=True,
    )
    assert "alpha" in compiled_all
    assert "beta" in compiled_all
    assert compiled_all["alpha"].domain == "alpha"
    assert compiled_all["beta"].domain == "beta"
    assert len(compiled_all) == 2
    store3 = SleepBriefingStore(ops_dir=ops_dir)
    assert store3.get("alpha") == compiled_all["alpha"]
    assert store3.get("beta") == compiled_all["beta"]


# ---------------------------------------------------------------------------
# 2. FadeMem adaptive Ebbinghaus decay & scar management
# ---------------------------------------------------------------------------


def test_fademem_exact_ebbinghaus_decay_formula() -> None:
    t0 = 10_000.0
    stability = 3600.0
    scar = AdaptiveScar.create(
        scar_id="ebbinghaus-1",
        summary="Verify exact exponential retention curve",
        file_glob="fractalpus/**/*.py",
        priority="P2",
        stability=stability,
        now=t0,
    )
    for elapsed in (0.0, 900.0, 3600.0, 7200.0, 14400.0):
        expected = math.exp(-elapsed / stability)
        assert scar.retention(t0 + elapsed) == pytest.approx(expected, rel=1e-12, abs=1e-12)
    # Time before last_accessed_ts clamps elapsed to 0.0 -> retention 1.0
    assert scar.retention(t0 - 500.0) == pytest.approx(1.0)


def test_fademem_reinforcement_outlasts_unreferenced_scar() -> None:
    t0 = 10_000.0
    stability = 1000.0
    unreferenced = AdaptiveScar.create(
        scar_id="unref",
        summary="Rarely touched warning",
        file_glob="fractalpus/a.py",
        priority="P2",
        stability=stability,
        now=t0,
    )
    reinforced = AdaptiveScar.create(
        scar_id="reinf",
        summary="Frequently hit invariant warning",
        file_glob="fractalpus/b.py",
        priority="P2",
        stability=stability,
        now=t0,
    ).reinforce(now=t0, factor=REINFORCEMENT_FACTOR)

    assert reinforced.hit_count == 1
    assert reinforced.stability == pytest.approx(stability * 1.8)
    assert reinforced.last_accessed_ts == pytest.approx(t0)

    later = t0 + 1800.0
    assert unreferenced.retention(later) == pytest.approx(math.exp(-1800.0 / 1000.0))
    assert reinforced.retention(later) == pytest.approx(math.exp(-1800.0 / 1800.0))
    assert reinforced.retention(later) > unreferenced.retention(later)

    # Also verify manager reinforcement path.
    mgr = FadeMemScarManager(ops_dir=None)
    mgr.add(unreferenced, now=t0)
    mgr.add(
        AdaptiveScar.create(
            scar_id="reinf-mgr",
            summary="Manager-reinforced scar",
            file_glob="fractalpus/c.py",
            priority="P2",
            stability=stability,
            now=t0,
        ),
        now=t0,
    )
    updated = mgr.reinforce("reinf-mgr", now=t0)
    assert updated.hit_count == 1
    assert updated.stability == pytest.approx(stability * 1.8)
    assert updated.retention(later) > unreferenced.retention(later)


def test_fademem_budget_selection_retains_p0_p1_and_archives_zombies_and_stale() -> None:
    t0 = 1_000.0
    mgr = FadeMemScarManager(ops_dir=None, retention_threshold=0.2)

    p0 = AdaptiveScar.create(
        scar_id="p0-inv",
        summary="Never drop active P0 security invariant even when byte budget is tiny",
        file_glob="fractalpus/security.py",
        priority="P0",
        stability=100.0,
        now=t0,
    )
    p1 = AdaptiveScar.create(
        scar_id="p1-inv",
        summary="Never drop active P1 schema invariant even when byte budget is tiny",
        file_glob="fractalpus/schema.py",
        priority="P1",
        stability=100.0,
        now=t0,
    )
    zombie = AdaptiveScar.create(
        scar_id="zombie-resolved",
        summary="Old resolved bug that should be archived",
        file_glob="fractalpus/old.py",
        priority="P2",
        stability=86_400.0,
        now=t0,
    )
    stale = AdaptiveScar.create(
        scar_id="stale-p3",
        summary="Unreferenced low-priority note that decayed below threshold",
        file_glob="fractalpus/misc.py",
        priority="P3",
        stability=100.0,
        now=t0,
    )
    fresh_high_value = AdaptiveScar.create(
        scar_id="fresh-compact",
        summary="Compact P2 hint",
        file_glob="fractalpus/hot.py",
        priority="P2",
        stability=100_000.0,
        hit_count=5,
        now=t0,
    )
    fresh_bulky = AdaptiveScar.create(
        scar_id="fresh-bulky",
        summary="Very bulky low-density P3 guidance " + ("word " * 40),
        file_glob="fractalpus/cold.py",
        priority="P3",
        stability=100_000.0,
        hit_count=0,
        now=t0,
    )

    for scar in (p0, p1, zombie, stale, fresh_high_value, fresh_bulky):
        mgr.add(scar, now=t0)
    mgr.resolve("zombie-resolved", now=t0 + 10.0)

    later = t0 + 1000.0  # stale retention = exp(-10) << 0.2; P0/P1 protected regardless
    assert stale.retention(later) < 0.2
    assert fresh_high_value.net_value_per_byte(later) > fresh_bulky.net_value_per_byte(later)

    budget = p0.byte_size + p1.byte_size + fresh_high_value.byte_size + 2
    selection = mgr.select_for_budget(
        budget,
        now=later,
        evict_stale=True,
        max_resolved_age_seconds=60.0,
    )

    assert isinstance(selection, FadeMemSelection)
    active_ids = {s.scar_id for s in selection.active}
    archived_ids = {s.scar_id for s in selection.archived}

    assert {"p0-inv", "p1-inv"}.issubset(active_ids)
    assert "fresh-compact" in active_ids
    assert "zombie-resolved" in archived_ids
    assert "stale-p3" in archived_ids
    assert "fresh-bulky" not in active_ids
    assert selection.protected_retained_count == 2
    assert selection.stale_archived_count >= 2
    assert selection.byte_budget == budget
    assert selection.total_bytes == sum(s.byte_size for s in selection.active)
    assert {s.scar_id for s in mgr.archived_scars} >= {"zombie-resolved", "stale-p3"}
    assert {"zombie-resolved", "stale-p3"}.isdisjoint({s.scar_id for s in mgr.active_scars})


def test_fademem_audit_log_is_append_only_and_preserves_decision_contracts() -> None:
    t0 = 2_000.0
    mgr = FadeMemScarManager(ops_dir=None, retention_threshold=0.5)
    scar = AdaptiveScar.create(
        scar_id="audit-scar",
        summary="Track immutable DecisionContractV1 and DecisionEffectV1",
        file_glob="fractalpus/context_membrane/*.py",
        priority="P2",
        stability=50.0,
        now=t0,
    )
    assert scar.audit_contract["schema_version"] == "DecisionContractV1"
    assert scar.audit_effect["schema_version"] == "DecisionEffectV1"

    mgr.add(scar, now=t0)
    count_after_add = len(mgr.audit_log)
    snapshot_after_add = list(mgr.audit_log)
    assert count_after_add >= 1

    mgr.reinforce("audit-scar", now=t0 + 5.0)
    count_after_reinforce = len(mgr.audit_log)
    assert count_after_reinforce > count_after_add

    mgr.resolve("audit-scar", now=t0 + 10.0)
    count_after_resolve = len(mgr.audit_log)
    assert count_after_resolve > count_after_reinforce

    selection = mgr.select_for_budget(100, now=t0 + 500.0, evict_stale=True)
    assert selection.audit_log_count == len(mgr.audit_log)
    assert selection.audit_log_count >= count_after_resolve

    # Original entries remain intact at the start of the append-only log.
    assert list(mgr.audit_log[:count_after_add]) == snapshot_after_add
    for entry in snapshot_after_add:
        text = str(entry)
        assert "DecisionContractV1" in text
        assert "DecisionEffectV1" in text

    # Round-trip preserves audit contract/effect metadata.
    restored = AdaptiveScar.from_dict(scar.to_dict())
    assert restored.audit_contract == scar.audit_contract
    assert restored.audit_effect == scar.audit_effect


def test_fademem_flag_changed_files_matches_recursive_globs_and_leaves_unrelated_untouched() -> None:
    t0 = 5_000.0
    mgr = FadeMemScarManager(ops_dir=None)
    s_recursive = AdaptiveScar.create(
        scar_id="glob-recursive",
        summary="Covers nested modules under context_membrane",
        file_glob="fractalpus/context_membrane/**/*.py",
        priority="P1",
        now=t0,
    )
    s_top_star = AdaptiveScar.create(
        scar_id="glob-scripts",
        summary="Covers scripts python files",
        file_glob="scripts/*.py",
        priority="P2",
        now=t0,
    )
    s_unrelated = AdaptiveScar.create(
        scar_id="glob-unrelated",
        summary="Covers unrelated docs directory",
        file_glob="docs/**/*.md",
        priority="P2",
        now=t0,
    )
    for scar in (s_recursive, s_top_star, s_unrelated):
        mgr.add(scar, now=t0)

    flagged = mgr.flag_changed_files(
        [
            "./fractalpus/context_membrane/deep/sub.py",
            "scripts\\check_public_hygiene.py",
        ],
        now=t0 + 30.0,
        jev_recheck_requested=True,
    )
    flagged_map = {s.scar_id: s for s in flagged}
    assert {"glob-recursive", "glob-scripts"}.issubset(flagged_map)
    assert "glob-unrelated" not in flagged_map

    assert flagged_map["glob-recursive"].needs_recheck is True
    assert flagged_map["glob-recursive"].recheck_reason
    assert "fractalpus/context_membrane/deep/sub.py" in flagged_map["glob-recursive"].recheck_changed_files

    assert flagged_map["glob-scripts"].needs_recheck is True
    assert "scripts/check_public_hygiene.py" in flagged_map["glob-scripts"].recheck_changed_files

    active_by_id = {s.scar_id: s for s in mgr.active_scars}
    assert active_by_id["glob-unrelated"].needs_recheck is False
    assert active_by_id["glob-unrelated"].recheck_changed_files == ()


def test_fademem_adaptive_scar_validation() -> None:
    with pytest.raises(ValueError):
        AdaptiveScar.create(scar_id="bad-p", summary="x", file_glob="a.py", priority="P9")
    with pytest.raises(ValueError):
        AdaptiveScar.create(scar_id="bad-s0", summary="x", file_glob="a.py", stability=0.0)
    with pytest.raises(ValueError):
        AdaptiveScar.create(scar_id="bad-snan", summary="x", file_glob="a.py", stability=float("nan"))
    with pytest.raises(ValueError):
        AdaptiveScar.create(scar_id="bad-hit", summary="x", file_glob="a.py", hit_count=-1)


# ---------------------------------------------------------------------------
# 3. Strict ops_dir=None hygiene (ZERO disk writes, ZERO .ops or ledger files)
# ---------------------------------------------------------------------------


def test_strict_ops_dir_none_creates_zero_files_or_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    now = 1_700_000_100.0

    # 1. SleepBriefingStore in-memory only
    store = SleepBriefingStore(ops_dir=None)
    scar_a = AdaptiveScar.create(
        scar_id="mem-a",
        summary="Pure in-memory scar A",
        file_glob="fractalpus/**/*.py",
        priority="P1",
        stability=100.0,
        domain="core",
        now=now,
    )
    scar_b = AdaptiveScar.create(
        scar_id="mem-b",
        summary="Pure in-memory scar B",
        file_glob="tests/*.py",
        priority="P3",
        stability=10.0,
        domain="tests",
        now=now,
    )
    store.compile_domain("core", invariants=("No disk writes",), scars=(scar_a,), now=now)
    store.compile_all({"extra": {"notes": ("Extra note",)}}, now=now)
    store.precompute_from_scars((scar_a, scar_b), now=now)
    assert store.get("core") is not None

    # 2. FadeMemScarManager in-memory only
    mgr = FadeMemScarManager(ops_dir=None, retention_threshold=0.2)
    mgr.add(scar_a, now=now)
    mgr.add(scar_b, now=now)
    mgr.reinforce("mem-a", now=now + 5.0)
    mgr.resolve("mem-b", now=now + 10.0)
    mgr.select_for_budget(200, now=now + 500.0, evict_stale=True)
    mgr.flag_changed_files(["fractalpus/mod.py"], now=now + 510.0)

    # 3. MemoRAGClueIndex in-memory only + sanitize flows
    with MemoRAGClueIndex(ops_dir=None) as idx:
        clue, pheromones = idx.record_dead_end(
            scope="fractalpus/core/engine.py",
            coupled_scopes=("fractalpus/core/types.py",),
            hypothesis="Cache bypass fixes race condition",
            reason="Deadlocked under concurrent load",
            author_cid="worker-1",
            worktree_id="wt-mem",
            tags=("concurrency",),
            now=now,
        )
        assert isinstance(clue, DeadEndClue)
        assert len(pheromones) >= 2
        hits = idx.query_coupled("fractalpus/core/types.py", now=now + 1.0)
        assert hits
        header = idx.build_clue_header(scopes=("fractalpus/core/types.py",), now=now + 1.0)
        assert header.byte_size < DEFAULT_CLUE_HEADER_MAX_BYTES
        assert idx.active_clues(now=now + 1.0)
        assert idx.supersede_clue(clue.clue_id) is True

    assert sanitize_public_text("clean public message", strict=True) == "clean public message"
    with pytest.raises(LeakageError):
        sanitize_public_text(_fake_win_user_path(), strict=True)

    # Hard assertion: zero artifacts created anywhere in tmp_path.
    assert not (tmp_path / ".ops").exists()
    assert not (tmp_path / "capability_ledger.jsonl").exists()
    assert list(tmp_path.rglob("*")) == []


# ---------------------------------------------------------------------------
# 4. MemoRAG System-1 clue header & cross-lane repel-pheromone discovery
# ---------------------------------------------------------------------------


def test_memorag_constants_and_clue_header_strict_byte_cap() -> None:
    assert MEMORAG_SCHEMA_VERSION == "1.0"
    assert DEFAULT_CLUE_HEADER_MAX_BYTES == 2048
    assert DEFAULT_CLUE_TTL_SECONDS == 3600.0

    now = 1_700_000_000.0
    idx = MemoRAGClueIndex(ops_dir=None)
    for i in range(45):
        idx.record_dead_end(
            scope=f"fractalpus/mod_{i}.py",
            coupled_scopes=(f"fractalpus/coupled_{i}.py",),
            hypothesis=f"Hypothesis #{i}: " + ("retries mask timeout bug " * 5),
            reason=f"Falsified #{i}: " + ("causes cascading backlog café 🚀 " * 5),
            now=now + i,
        )

    header = idx.build_clue_header(now=now + 100.0)
    assert isinstance(header, MemoRAGClueHeader)
    encoded = header.text.encode("utf-8")
    assert header.max_bytes == 2048
    assert header.byte_size == len(encoded)
    assert header.byte_size < 2048
    assert encoded.decode("utf-8") == header.text
    assert header.truncated is True
    assert header.total_matching_clues == 45
    assert header.clue_count < header.total_matching_clues
    assert len(header.included_clue_ids) == header.clue_count
    assert header.mode == "deterministic_offline"

    small = idx.build_clue_header(max_bytes=256, now=now + 100.0)
    assert small.byte_size == len(small.text.encode("utf-8")) < 256
    assert small.truncated is True

    with pytest.raises(ValueError):
        MemoRAGClueIndex(ops_dir=None, max_header_bytes=127)
    with pytest.raises(ValueError):
        MemoRAGClueIndex(ops_dir=None, max_header_bytes=2049)


def test_memorag_cross_lane_repel_pheromone_discovery_and_supersede() -> None:
    now = 1_700_000_000.0
    idx = MemoRAGClueIndex(ops_dir=None)

    clue, pheromones = idx.record_dead_end(
        scope="fractalpus/context_membrane/joint_sufficiency.py",
        coupled_scopes=(
            "fractalpus/context_membrane/sleep_briefing_fademem.py",
            "fractalpus/stigmergic_board/memorag_clue_index.py",
        ),
        hypothesis="Global lock solves stale read",
        reason="Deadlocked cross-lane recall under concurrent writes",
        author_cid="lane-alpha",
        tags=("lock", "deadlock"),
        now=now,
    )
    assert isinstance(clue, DeadEndClue)
    assert DeadEndClue.from_dict(clue.to_dict()) == clue
    assert all(p.kind == "repel" for p in pheromones)

    # Sibling querying a coupled file immediately retrieves the repel clue.
    coupled_hits = idx.query_coupled(
        "fractalpus/context_membrane/sleep_briefing_fademem.py",
        kind="repel",
        now=now + 5.0,
    )
    assert coupled_hits
    assert all(p.kind == "repel" for p in coupled_hits)
    assert any(clue.clue_id in (p.summary + " " + p.evidence) or clue.hypothesis in (p.summary + " " + p.evidence) for p in coupled_hits)

    # Superseding removes the dead-end from active queries and clue headers.
    assert idx.supersede_clue(clue.clue_id, replacement_id="clue-v2") is True
    assert idx.supersede_clue(clue.clue_id) is False
    assert idx.supersede_clue("nonexistent-clue-id") is False

    assert idx.query_coupled("fractalpus/context_membrane/sleep_briefing_fademem.py", now=now + 6.0) == []
    assert idx.active_clues(scopes=("fractalpus/context_membrane/joint_sufficiency.py",), now=now + 6.0) == []
    header_after = idx.build_clue_header(
        scopes=("fractalpus/context_membrane/sleep_briefing_fademem.py",),
        now=now + 6.0,
    )
    assert clue.clue_id not in header_after.included_clue_ids
    assert header_after.clue_count == 0


@pytest.mark.parametrize(
    "bad_text",
    [
        _fake_win_user_path(),
        _fake_posix_home_path(),
        _fake_macos_user_path(),
        _fake_sk_token(),
        _fake_ghp_token(),
    ],
)
def test_sanitize_public_text_strict_rejects_paths_and_tokens(bad_text: str) -> None:
    with pytest.raises(LeakageError):
        sanitize_public_text(bad_text, strict=True)


def test_sanitize_public_text_strict_rejects_ops_term_and_memorag_rejects_ops_leakage() -> None:
    with pytest.raises(LeakageError):
        sanitize_public_text(_fake_ops_posix_ref(), strict=True, private_terms=(".ops/",))

    idx = MemoRAGClueIndex(ops_dir=None)
    for bad in (_fake_ops_posix_ref(), _fake_ops_win_ref(), _fake_win_user_path(), _fake_sk_token(), _fake_ghp_token()):
        with pytest.raises(LeakageError):
            idx.record_dead_end(
                scope="fractalpus/a.py",
                hypothesis=bad,
                reason="unsafe",
            )


def test_memorag_explicit_ops_dir_persists_repel_clues_across_instances(tmp_path: Path) -> None:
    ops_dir = tmp_path / "shared_ops"
    now = time.time()

    with MemoRAGClueIndex(ops_dir=ops_dir) as idx1:
        clue, _ = idx1.record_dead_end(
            scope="fractalpus/alpha.py",
            coupled_scopes=("fractalpus/beta.py",),
            hypothesis="Unbounded retry loop",
            reason="Exhausted worker pool immediately",
            tags=("retry",),
            now=now,
        )
        assert clue.clue_id

        with MemoRAGClueIndex(ops_dir=ops_dir) as idx2:
            persisted = idx2.query_coupled("fractalpus/beta.py", kind="repel", now=now + 1.0)
            assert persisted
            assert all(p.kind == "repel" for p in persisted)
            assert any("Unbounded retry loop" in (p.summary + " " + p.evidence) for p in persisted)

            active_in_idx2 = idx2.active_clues("fractalpus/beta.py", now=now + 1.0)
            assert any(c.clue_id == clue.clue_id for c in active_in_idx2)

            header_in_idx2 = idx2.build_clue_header("fractalpus/beta.py", now=now + 1.0)
            assert clue.clue_id in header_in_idx2.included_clue_ids
            assert "Unbounded retry loop" in header_in_idx2.text

            assert idx2.supersede_clue(clue.clue_id) is True
            assert idx2.query_coupled("fractalpus/beta.py", kind="repel", now=now + 2.0) == []
            assert idx2.active_clues("fractalpus/beta.py", now=now + 2.0) == []
            assert idx1.query_coupled("fractalpus/beta.py", kind="repel", now=now + 2.0) == []
            assert idx1.active_clues("fractalpus/beta.py", now=now + 2.0) == []


# ---------------------------------------------------------------------------
# 5. Pass-1 Astra regression tests
# ---------------------------------------------------------------------------


def test_strict_ops_dir_none_hygiene_even_with_env_ops_dir_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_ops = tmp_path / "env_ops"
    env_ops.mkdir()
    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(env_ops))
    now = 1_700_000_200.0

    store = SleepBriefingStore(ops_dir=None)
    scar = AdaptiveScar.create(
        scar_id="env-hygiene-scar",
        summary="No telemetry leak when ops_dir is None",
        file_glob="fractalpus/**/*.py",
        priority="P1",
        stability=50.0,
        domain="core",
        now=now,
    )
    store.compile_domain("core", invariants=("Zero leaks",), scars=(scar,), now=now)
    store.compile_all({"aux": {"notes": ("Aux note",)}}, now=now)
    store.precompute_from_scars((scar,), now=now)
    assert store.get("core") is not None
    with pytest.raises(LeakageError):
        store.compile_domain("core", notes=(_fake_win_user_path(),), now=now)

    mgr = FadeMemScarManager(ops_dir=None, retention_threshold=0.5)
    mgr.add(scar, now=now)
    mgr.reinforce("env-hygiene-scar", now=now + 5.0)
    mgr.resolve("env-hygiene-scar", now=now + 10.0)
    mgr.select_for_budget(100, now=now + 500.0, evict_stale=True)
    with pytest.raises(LeakageError):
        mgr.flag_changed_files([".ops/" + "private"], now=now + 510.0)

    with MemoRAGClueIndex(ops_dir=None) as idx:
        clue, _ = idx.record_dead_end(
            scope="fractalpus/core/a.py",
            coupled_scopes=("fractalpus/core/b.py",),
            hypothesis="Env var must not trigger writes",
            reason="Pure memory mode",
            now=now,
        )
        assert idx.query_coupled("fractalpus/core/b.py", now=now + 1.0)
        assert idx.active_clues("fractalpus/core/b.py", now=now + 1.0)
        assert idx.build_clue_header("fractalpus/core/b.py", now=now + 1.0).clue_count == 1
        with pytest.raises(LeakageError):
            idx.record_dead_end(
                scope="fractalpus/core/a.py",
                hypothesis=_fake_sk_token(),
                reason="Must reject without writing ledger",
                now=now,
            )
        assert idx.supersede_clue(clue.clue_id) is True

    assert list(cwd_dir.rglob("*")) == []
    assert list(env_ops.rglob("*")) == []


def test_fademem_epoch_zero_timestamp_preserved_on_add() -> None:
    scar = AdaptiveScar.create(
        scar_id="epoch-zero",
        summary="Explicitly created at Unix epoch zero",
        file_glob="fractalpus/epoch.py",
        priority="P2",
        stability=1.0,
        now=0.0,
    )
    mgr = FadeMemScarManager(ops_dir=None)
    stored = mgr.add(scar, now=100.0)
    assert stored.created_at == pytest.approx(0.0)
    assert stored.last_accessed_ts == pytest.approx(0.0)
    assert stored.retention(100.0) == pytest.approx(math.exp(-100.0))


def test_fademem_mark_resolved_is_idempotent() -> None:
    scar = AdaptiveScar.create(
        scar_id="resolve-idem",
        summary="Resolving twice must keep original resolved_at",
        file_glob="fractalpus/resolve.py",
        now=100.0,
    )
    first = scar.mark_resolved(now=102.0)
    second = first.mark_resolved(now=110.0)
    assert second.resolved is True
    assert second.resolved_at == pytest.approx(102.0)


def test_fademem_flag_changed_files_rejects_leakage_without_mutation() -> None:
    mgr = FadeMemScarManager(ops_dir=None)
    scar = AdaptiveScar.create(
        scar_id="glob-any",
        summary="Watch all files for recheck",
        file_glob="**/*",
        priority="P1",
        now=100.0,
    )
    mgr.add(scar, now=100.0)
    audit_count_before = len(mgr.audit_log)

    with pytest.raises(LeakageError):
        mgr.flag_changed_files([".ops/" + "private"], now=120.0)

    assert mgr.active_scars[0].needs_recheck is False
    assert mgr.active_scars[0].recheck_changed_files == ()
    assert len(mgr.audit_log) == audit_count_before


def test_memorag_expired_coupling_does_not_leak_unrelated_live_clue() -> None:
    idx = MemoRAGClueIndex(ops_dir=None)
    idx.record_dead_end(
        scope="fractalpus/a.py",
        coupled_scopes=("fractalpus/b.py",),
        hypothesis="Short-lived bridge between A and B",
        reason="Timed out quickly",
        ttl_seconds=10.0,
        now=0.0,
    )
    live_b, _ = idx.record_dead_end(
        scope="fractalpus/b.py",
        hypothesis="Unrelated live failure on B only",
        reason="Active on B",
        ttl_seconds=3600.0,
        now=0.0,
    )

    hits_on_a = idx.query_coupled("fractalpus/a.py", now=100.0)
    assert hits_on_a == []
    assert not any(live_b.clue_id in (p.summary + " " + p.evidence) for p in hits_on_a)


def test_memorag_supersede_clue_rejects_private_replacement_id_without_mutation() -> None:
    idx = MemoRAGClueIndex(ops_dir=None)
    clue, _ = idx.record_dead_end(
        scope="fractalpus/a.py",
        coupled_scopes=("fractalpus/b.py",),
        hypothesis="Must stay active when replacement_id leaks",
        reason="Validation guard check",
        now=100.0,
    )

    for bad_id in (".ops/" + "bad", _fake_sk_token()):
        with pytest.raises(LeakageError):
            idx.supersede_clue(clue.clue_id, replacement_id=bad_id)

    assert any(c.clue_id == clue.clue_id for c in idx.active_clues("fractalpus/a.py", now=101.0))
    assert idx.query_coupled("fractalpus/b.py", now=101.0)


def test_fademem_jsonl_audit_prefix_preserved_and_archive_effect_appended(tmp_path: Path) -> None:
    ops_dir = tmp_path / "fademem_ops"
    mgr = FadeMemScarManager(ops_dir=ops_dir, retention_threshold=0.5)
    scar = AdaptiveScar.create(
        scar_id="jsonl-prefix-scar",
        summary="Persist append-only audit log across eviction",
        file_glob="fractalpus/audit.py",
        priority="P2",
        stability=10.0,
        now=0.0,
    )
    mgr.add(scar, now=0.0)
    mgr.reinforce("jsonl-prefix-scar", now=1.0)

    jsonl_files = sorted(ops_dir.rglob("*.jsonl"))
    assert len(jsonl_files) == 1
    audit_path = jsonl_files[0]
    before_lines = audit_path.read_bytes().splitlines()
    assert len(before_lines) >= 2

    mgr.select_for_budget(10, now=200.0, evict_stale=True)

    after_lines = audit_path.read_bytes().splitlines()
    assert len(after_lines) > len(before_lines)
    assert after_lines[: len(before_lines)] == before_lines

    appended_text = b"\n".join(after_lines[len(before_lines) :]).decode("utf-8")
    assert "DecisionEffectV1" in appended_text
    assert "archive" in appended_text.lower()


def test_fademem_net_value_per_byte_beats_fifo_and_zero_budget_retains_protected() -> None:
    t0 = 1_000.0
    mgr = FadeMemScarManager(ops_dir=None, retention_threshold=0.1)

    p0 = AdaptiveScar.create(
        scar_id="prot-p0",
        summary="Critical P0 invariant stays active even at zero budget",
        file_glob="fractalpus/p0.py",
        priority="P0",
        stability=10_000.0,
        now=t0,
    )
    p1 = AdaptiveScar.create(
        scar_id="prot-p1",
        summary="Critical P1 invariant stays active even at zero budget",
        file_glob="fractalpus/p1.py",
        priority="P1",
        stability=10_000.0,
        now=t0,
    )
    # Inserted BEFORE high_density so naive FIFO selection would pick low_density and drop high_density.
    low_density = AdaptiveScar.create(
        scar_id="low-density-bulky",
        summary="Bulky low-density guidance " + ("detail " * 18),
        file_glob="fractalpus/low.py",
        priority="P3",
        stability=10_000.0,
        hit_count=0,
        now=t0,
    )
    high_density = AdaptiveScar.create(
        scar_id="high-density-compact",
        summary="Sharp compact P2 rule",
        file_glob="fractalpus/high.py",
        priority="P2",
        stability=10_000.0,
        hit_count=5,
        now=t0,
    )
    assert low_density.byte_size > high_density.byte_size
    assert high_density.net_value_per_byte(t0) > low_density.net_value_per_byte(t0)

    for scar in (low_density, p0, p1, high_density):
        mgr.add(scar, now=t0)

    # Budget fits P0 + P1 + low_density individually, OR P0 + P1 + high_density, but not both P2/P3 together.
    budget = p0.byte_size + p1.byte_size + low_density.byte_size
    assert budget < p0.byte_size + p1.byte_size + low_density.byte_size + high_density.byte_size
    selection = mgr.select_for_budget(budget, now=t0, evict_stale=False)
    active_ids = {s.scar_id for s in selection.active}
    assert "prot-p0" in active_ids
    assert "prot-p1" in active_ids
    assert "high-density-compact" in active_ids
    assert "low-density-bulky" not in active_ids

    zero_selection = mgr.select_for_budget(0, now=t0, evict_stale=False)
    zero_active_ids = {s.scar_id for s in zero_selection.active}
    assert "prot-p0" in zero_active_ids
    assert "prot-p1" in zero_active_ids
    assert "high-density-compact" not in zero_active_ids
    assert "low-density-bulky" not in zero_active_ids


def test_live_consumer_project_for_consumer_wires_sleep_briefing_and_fademem() -> None:
    from fractalpus.context_membrane import project_for_consumer

    store = SleepBriefingStore(ops_dir=None)
    store.compile_domain(
        "routing",
        notes=["Always preserve locked receipts during membrane projection."],
        invariants=["P0: never drop exit_code receipts"],
    )
    mgr = FadeMemScarManager(ops_dir=None)
    mgr.add(
        AdaptiveScar.create(
            scar_id="wiring-scar-1",
            summary="Verify live consumer wiring before merge",
            file_glob="fractalpus/context_membrane/*.py",
            priority="P1",
            now=100.0,
        ),
        now=100.0,
    )

    projection = project_for_consumer(
        "exit_code=0 all checks green",
        consumer_role="l0_strategy",
        max_bytes=2048,
        briefing_store=store,
        briefing_domain="routing",
        scar_manager=mgr,
    )
    assert "sleep_briefing_routing" in projection.included_shard_ids
    assert "fademem_scar_wiring-scar-1" in projection.included_shard_ids
    assert "Verify live consumer wiring before merge" in projection.projected_text


def test_live_consumer_stigmergic_board_build_clue_header_wires_memorag(tmp_path: Path) -> None:
    from fractalpus.stigmergic_board import StigmergicBoard

    board = StigmergicBoard(board_dir=tmp_path / "board")
    try:
        idx = MemoRAGClueIndex(board=board)
        clue, _ = idx.record_dead_end(
            scope="fractalpus/bus/dispatch.py",
            coupled_scopes=("fractalpus/cli.py",),
            hypothesis="Polling loop in parent turn",
            reason="Violates push-dont-poll invariant",
            now=100.0,
        )
        header = board.build_clue_header("fractalpus/cli.py", max_bytes=1024, now=101.0)
        assert header["clue_count"] >= 1
        assert clue.clue_id in header["included_clue_ids"]
        assert header["byte_size"] < 1024
        assert "Polling loop in parent turn" in header["text"]
    finally:
        board.close()
