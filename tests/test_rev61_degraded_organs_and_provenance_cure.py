"""Behavioral regression tests for Rev61-W2 (#2604):
1. Speciation / specialization literal Windows GUID & brace filenames + telemetry.
2. BudgetLedger cross-worktree & rotated reservation reconciliation + telemetry.
3. Canonical string provenance ("live_execution") in capability_discovery & native_cutover.
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget import (
    BudgetLedger,
    CommitReceipt,
    InsufficientBudgetError,
    ReservationNotFoundError,
    ReservationStateError,
)
from fractalpus.bus_cells import budget_circuit_cell
from fractalpus.capability_discovery import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    PROVENANCE_UNKNOWN,
    _read_ledger_summary_fast,
    build_action_time_capability_index,
    normalize_ledger_record,
    record_capability_event,
)
from fractalpus.effective_work import is_live_event
from fractalpus.native_cutover.ledger import (
    record_native_invocation,
    summarize_native_ledger,
)
from fractalpus.specialization._helpers import (
    _globs_overlap,
    _local_fit_score,
    _normalize_owned_glob,
    partition_files_into_disjoint_globs,
    validate_squad_blueprint_disjointness,
)
from fractalpus.specialization.models import SquadBlueprintV1, SquadMemberV1
from fractalpus.squads.speciation_engine import SpeciationEngine


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_linked_worktree_layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a real primary repo + two linked worktree gitdir/commondir layouts."""
    primary = tmp_path / "primary"
    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    for p in (primary, wt_a, wt_b):
        (p / ".ops").mkdir(parents=True, exist_ok=True)
    common_git = primary / ".git"
    (common_git / "worktrees" / "wt-a").mkdir(parents=True, exist_ok=True)
    (common_git / "worktrees" / "wt-b").mkdir(parents=True, exist_ok=True)
    for name, wt in (("wt-a", wt_a), ("wt-b", wt_b)):
        meta = common_git / "worktrees" / name
        (meta / "commondir").write_text("../..\n", encoding="utf-8")
        (meta / "gitdir").write_text(f"{(wt / '.git').as_posix()}\n", encoding="utf-8")
        (wt / ".git").write_text(f"gitdir: {meta.as_posix()}\n", encoding="utf-8")
    return primary, wt_a, wt_b


# ---------------------------------------------------------------------------
# 1. Speciation / specialization literal Windows GUID & brace paths + telemetry
# ---------------------------------------------------------------------------


def test_specialization_handles_windows_guid_braces_and_rejects_expansions(
    tmp_path: Path,
) -> None:
    guid_file = "{2D1F857F-C197-4CAA-A777-1152E79ACFA4} - OProcSessId.dat"
    nested_guid = "cache/{2D1F857F-C197-4CAA-A777-1152E79ACFA4}/session.dat"
    other_guid = "{AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE} - OProcSessId.dat"
    route_file = "routes/users/{id}/profile.ts"

    assert _normalize_owned_glob(guid_file) == guid_file
    assert _normalize_owned_glob(f"./{nested_guid}") == nested_guid
    assert _normalize_owned_glob(route_file) == route_file

    # Exact literal overlap semantics for GUID/brace paths
    assert _globs_overlap(guid_file, guid_file) is True
    assert _globs_overlap(guid_file, other_guid) is False
    assert _globs_overlap("*.dat", guid_file) is True
    assert _globs_overlap("cache/**", nested_guid) is True
    assert _globs_overlap("src/**", guid_file) is False

    # Unsupported glob brace-expansion and malformed braces still fail closed
    for bad in (
        "src/{a,b}.py",
        "tests/test_{1..5}.py",
        "src/{a,{b,c}}.py",
        "src/{unclosed.py",
        "src/unopened}.py",
        "src/{}.py",
        "src/{cross/seg}.py",
    ):
        with pytest.raises(ValueError, match="Unsupported brace syntax"):
            _normalize_owned_glob(bad)

    # Partitioning & blueprint disjointness succeed on real Windows GUID files + emit live ledger
    repo = tmp_path / "spec_repo"
    (repo / ".ops").mkdir(parents=True)
    files = [
        guid_file,
        nested_guid,
        "docs/guide.md",
        "docs/archive/legacy.md",
        "crates/cul/src/lib.rs",
    ]
    buckets = partition_files_into_disjoint_globs(files, repo_root=repo)
    assert len(buckets) >= 3
    flattened = [g for _, globs in buckets for g in globs]
    assert guid_file in flattened

    blueprint = SquadBlueprintV1(
        squad_id="win-guid-squad",
        version="1.0",
        domain_signature="win-guid",
        task_families=("win32",),
        state="ACTIVE",
        topology_mode="horizontal_vertical",
        members=tuple(
            SquadMemberV1(
                slot_suffix=label,
                base_role="builder",
                overlay_id=f"ov_{idx}",
                domain_focus="win32",
                owned_globs=globs,
                level="worker",
                instructions_delta="Own disjoint GUID and source slices cleanly.",
            )
            for idx, (label, globs) in enumerate(buckets)
        ),
    )
    ok, errs = validate_squad_blueprint_disjointness(blueprint, repo_root=repo)
    assert ok is True and errs == []

    # SpeciationEngine end-to-end on a temp repo containing a real Windows GUID filename
    for rel in (guid_file, "crates/cul/Cargo.toml", "crates/cul/src/lib.rs", "docs/guide.md"):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# sample\n", encoding="utf-8")
    report = SpeciationEngine().run_speciation_cycle(repo, use_jev=False, persist=False)
    assert report.squads

    # Selector fit score emits canonical live_execution receipt
    fit = _local_fit_score(
        task_text="Fix win32 GUID parsing in specialization",
        task_family="win32",
        task_tags=["win32", "guid"],
        candidate={"role": "builder", "task_families": ["win32"], "tags": ["win32"]},
        repo_root=repo,
    )
    assert fit > 0.0

    rows = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    cap_stages = {(r["capability_id"], r["stage"], r["provenance"]) for r in rows}
    assert ("organ:specialization", "invoked", PROVENANCE_LIVE) in cap_stages
    assert ("organ:specialization", "effective", PROVENANCE_LIVE) in cap_stages
    assert ("organ:specialization_selector", "invoked", PROVENANCE_LIVE) in cap_stages
    assert ("organ:specialization_selector", "effective", PROVENANCE_LIVE) not in cap_stages
    assert all(isinstance(r["provenance"], str) and is_live_event(r) for r in rows)


# ---------------------------------------------------------------------------
# 2. Cross-worktree & rotated BudgetLedger reconciliation + telemetry
# ---------------------------------------------------------------------------


def test_budget_ledger_cross_worktree_commit_rollback_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary, wt_a, wt_b = _make_linked_worktree_layout(tmp_path)
    primary_db = primary / ".ops" / "budget_ledger.db"
    wt_a_db = wt_a / ".ops" / "budget_ledger.db"
    wt_b_db = wt_b / ".ops" / "budget_ledger.db"

    degraded: list[Any] = []
    monkeypatch.setattr(
        budget_circuit_cell,
        "record_degraded_organ",
        lambda *a, **kw: degraded.append((a, kw)),
    )

    with (
        BudgetLedger(primary_db, default_cap_usd=10.0, resolve_canonical_db=False) as primary_ledger,
        BudgetLedger(wt_a_db, default_cap_usd=10.0, resolve_canonical_db=False) as wt_a_ledger,
        BudgetLedger(wt_b_db, default_cap_usd=10.0, resolve_canonical_db=False) as wt_b_ledger,
    ):
        # Reserve in primary, finalize non-zero commit from linked worktree A via budget_finalize_launch
        h_primary = primary_ledger.reserve("lane-a", "org_bus", 0.25, lease_ttl_s=300.0)
        fin = budget_circuit_cell.budget_finalize_launch(
            wt_a_ledger, h_primary.reservation_id, ok=True, actual_usd=0.18
        )
        assert isinstance(fin, dict) and fin["action"] == "commit"
        assert fin["actual_usd"] == pytest.approx(0.18)
        assert fin["refund_usd"] == pytest.approx(0.07)
        assert degraded == []

        # Verify authoritative primary DB actually committed & conserved spend
        assert primary_ledger.current_spend("org_bus") == pytest.approx(0.18)
        assert primary_ledger.active_reserved("org_bus") == pytest.approx(0.0)

        # Reserve multi-scope in worktree A, commit_scopes from sibling worktree B
        h_multi = wt_a_ledger.reserve_scopes("lane-b", ["org_bus", "dogfood_run"], 0.15)
        receipts = wt_b_ledger.commit_scopes(h_multi, 0.12)
        assert len(receipts) == 2
        assert wt_a_ledger.current_spend("org_bus") == pytest.approx(0.12)
        assert wt_a_ledger.current_spend("dogfood_run") == pytest.approx(0.12)

        # Reserve in primary, rollback from worktree B genuinely frees reserved budget in primary
        h_rb = primary_ledger.reserve("lane-rb", "org_bus", 0.50, lease_ttl_s=300.0)
        assert primary_ledger.active_reserved("org_bus") == pytest.approx(0.50)
        assert wt_b_ledger.rollback(h_rb.reservation_id, reason="aborted") is True
        assert primary_ledger.active_reserved("org_bus") == pytest.approx(0.0)

        # Reserve in worktree A, release_or_expire from primary frees it
        h_rel = wt_a_ledger.reserve("lane-rel", "org_bus", 0.40, lease_ttl_s=300.0)
        assert primary_ledger.release_or_expire(h_rel.reservation_id, reason="cleanup") is True
        assert wt_a_ledger.active_reserved("org_bus") == pytest.approx(0.0)

        # Rotated/pruned DB reconciliation mode records real COMMITTED row + enforces cap
        rec_rc = wt_a_ledger.commit(
            "rotated-missing-id", 0.30, reconcile_missing_scope="org_bus"
        )
        assert isinstance(rec_rc, CommitReceipt)
        assert rec_rc.scope_key == "org_bus"
        assert rec_rc.actual_usd == pytest.approx(0.30)
        assert wt_a_ledger.current_spend("org_bus") == pytest.approx(0.42)

        # Decimal conservation holds in wt_a_db (window_spend == sum of COMMITTED actual_usd)
        conn = sqlite3.connect(str(wt_a_db))
        try:
            committed = sum(
                (
                    Decimal(r[0])
                    for r in conn.execute(
                        "SELECT actual_usd FROM reservations WHERE scope_key='org_bus' AND state='COMMITTED'"
                    ).fetchall()
                ),
                Decimal("0"),
            )
            w_spent = Decimal(
                conn.execute(
                    "SELECT spent_usd FROM window_spend WHERE scope_key='org_bus'"
                ).fetchone()[0]
            )
            assert w_spent == committed == Decimal("0.42")
        finally:
            conn.close()

        # Cap enforcement still holds during unreserved reconciliation
        with pytest.raises(InsufficientBudgetError):
            wt_a_ledger.commit(
                "over-cap-rotated", 20.0, reconcile_missing_scope="org_bus"
            )

        # Strict fail-closed still raises when allow_missing=False
        with pytest.raises(ReservationNotFoundError):
            wt_a_ledger.commit("still-missing", 0.10, allow_missing=False)

    # Verify honest live_execution receipts written for organ:budget_ledger
    wt_a_rows = _read_jsonl(wt_a / ".ops" / "capability_ledger.jsonl")
    assert any(
        r["capability_id"] == "organ:budget_ledger"
        and r["stage"] == "effective"
        and r["provenance"] == PROVENANCE_LIVE
        and r["detail"].get("reconciled_cross_worktree") is True
        for r in wt_a_rows
    )
    assert all(isinstance(r["provenance"], str) and is_live_event(r) for r in wt_a_rows)


# ---------------------------------------------------------------------------
# 3. Canonical string provenance in capability_discovery & native_cutover
# ---------------------------------------------------------------------------


def test_capability_discovery_and_native_cutover_emit_canonical_string_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "prov_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    # Legacy dict-in-provenance caller (e.g. worktree_pool / architect_cones / peer_reviewer)
    evt = record_capability_event(
        repo,
        stage="invoked",
        capability_id="worktree_pool",
        execution_id="exec-wp-1",
        provenance={"selected_volume": "D:", "source": "worktree_pool"},
    )
    assert evt["provenance"] == PROVENANCE_LIVE
    assert evt["detail"]["selected_volume"] == "D:"
    assert evt["metadata"]["selected_volume"] == "D:"
    assert is_live_event(evt) is True

    # Synthetic provenance dict still maps to canonical synthetic_test string
    syn_evt = record_capability_event(
        repo,
        stage="invoked",
        capability_id="worktree_pool",
        execution_id="exec-wp-syn",
        provenance={"source": PROVENANCE_SYNTHETIC, "fixture": True},
    )
    assert syn_evt["provenance"] == PROVENANCE_SYNTHETIC
    assert syn_evt["detail"]["fixture"] is True
    assert is_live_event(syn_evt) is False

    # build_action_time_capability_index peer_reviewer:codex emits canonical string provenance
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "auto_leverage_when_enabled": True,
                    "codex": {"enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )
    import fractalpus.capability_discovery as cap_disc

    monkeypatch.setattr(
        cap_disc,
        "detect_peer_reviewers",
        lambda cwd=None: {"codex": {"available": True, "binary_available": True}},
    )
    idx = build_action_time_capability_index(repo)
    assert idx["ledger_events_emitted"] == 1

    # native_cutover.ledger emits canonical string provenance for both native and fallback
    nat_ok = record_native_invocation(
        repo,
        target="hooks",
        phase="runtime",
        used_native=True,
        elapsed_ms=4.0,
        binary_sha256="a" * 64,
    )
    nat_fb = record_native_invocation(
        repo,
        target="bus_comms",
        phase="runtime",
        used_native=False,
        elapsed_ms=50.0,
        fallback_reason="circuit_open",
    )
    for rec_res, expected_native in ((nat_ok, True), (nat_fb, False)):
        for ev in rec_res["events"]:
            assert ev["provenance"] == PROVENANCE_LIVE
            assert ev["used_native"] is expected_native
            assert isinstance(ev["detail"], dict) and ev["detail"]["target"]
            assert ev["detail"]["used_native"] is expected_native
            assert isinstance(ev["metadata"], dict) and ev["metadata"]["target"]
            assert ev["metadata"]["used_native"] is expected_native

    # Append a legacy dict-provenance historical row and confirm readers/aggregators stay clean
    ledger_path = ops / "capability_ledger.jsonl"
    legacy_row = {
        "schema_version": "1.0",
        "event_id": "evt_legacy_1",
        "execution_id": "exec_legacy_1",
        "capability_id": "native_blood_autopilot",
        "stage": "effective",
        "state": "effective",
        "provenance": {"target": "autopilot", "saved_ms": 12.5},
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(legacy_row) + "\n")

    norm = normalize_ledger_record(legacy_row)
    assert norm["provenance"] == PROVENANCE_UNKNOWN
    assert is_live_event(norm) is False
    assert norm["detail"]["target"] == "autopilot"
    assert norm["detail"]["saved_ms"] == 12.5

    fast = _read_ledger_summary_fast(ledger_path)
    assert fast["discovered"] >= 1
    assert fast["invoked"] >= 4
    assert fast["effective"] >= 2

    nat_summary = summarize_native_ledger(repo, ledger_path=ledger_path)
    assert nat_summary["invoked"] == 2
    assert nat_summary["effective"] == 2
    assert nat_summary["degraded"] == 1
    assert "hooks" in nat_summary["by_target"]
    assert "bus_comms" in nat_summary["by_target"]
    assert "autopilot" in nat_summary["by_target"]
    assert nat_summary["by_target"]["autopilot"]["saved_ms"] == pytest.approx(12.5)

    # Every newly written row before legacy_row has canonical string provenance (zero dicts!)
    all_rows = _read_jsonl(ledger_path)[:-1]
    assert all_rows
    assert all(isinstance(r["provenance"], str) for r in all_rows)
    peer_rows = [r for r in all_rows if r.get("capability_id") == "peer_reviewer:codex"]
    assert peer_rows and peer_rows[0]["provenance"] == PROVENANCE_LIVE
    assert peer_rows[0]["detail"]["provider"] == "codex"


# ---------------------------------------------------------------------------
# 4. Astra Pass-1 P1 regression guards (atomicity, active holds, policy,
#    unreadable peer, expired peer, non-live provenance preservation)
# ---------------------------------------------------------------------------


def test_budget_ledger_astra_p1_atomicity_policy_holds_and_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary, wt_a, wt_b = _make_linked_worktree_layout(tmp_path)
    primary_db = primary / ".ops" / "budget_ledger.db"
    wt_a_db = wt_a / ".ops" / "budget_ledger.db"
    wt_b_db = wt_b / ".ops" / "budget_ledger.db"

    with (
        BudgetLedger(primary_db, default_cap_usd=10.0, resolve_canonical_db=False) as primary_ledger,
        BudgetLedger(wt_a_db, default_cap_usd=10.0, resolve_canonical_db=False) as wt_a_ledger,
        BudgetLedger(wt_b_db, default_cap_usd=100.0, resolve_canonical_db=False) as wt_b_ledger,
    ):
        # P1 #1: Mixed-owner commit_scopes / rollback_scopes reject BEFORE mutating any DB
        h_p = primary_ledger.reserve("agent-p", "scope_mix", 1.0, lease_ttl_s=300.0)
        h_a = wt_a_ledger.reserve("agent-a", "scope_mix", 1.0, lease_ttl_s=300.0)
        with pytest.raises(ReservationStateError, match="Mixed-owner"):
            wt_a_ledger.commit_scopes([h_p, h_a], 1.0)
        assert primary_ledger.current_spend("scope_mix") == pytest.approx(0.0)
        assert primary_ledger.active_reserved("scope_mix") == pytest.approx(1.0)
        assert wt_a_ledger.current_spend("scope_mix") == pytest.approx(0.0)
        assert wt_a_ledger.active_reserved("scope_mix") == pytest.approx(1.0)

        with pytest.raises(ReservationStateError, match="Mixed-owner"):
            wt_a_ledger.rollback_scopes([h_a, h_p], reason="abort")
        assert primary_ledger.active_reserved("scope_mix") == pytest.approx(1.0)
        assert wt_a_ledger.active_reserved("scope_mix") == pytest.approx(1.0)

        # P1 #2: Reconciliation respects active reservations & rejects unconfigured scopes
        h_hold = wt_a_ledger.reserve("agent-hold", "scope_hold", 9.0, lease_ttl_s=300.0)
        with pytest.raises(InsufficientBudgetError):
            wt_a_ledger.commit("rot-overrun", 8.0, reconcile_missing_scope="scope_hold")
        assert wt_a_ledger.current_spend("scope_hold") == pytest.approx(0.0)
        assert wt_a_ledger.active_reserved("scope_hold") == pytest.approx(9.0)
        assert wt_a_ledger.rollback(h_hold.reservation_id) is True

        uncfg_db = tmp_path / "uncfg" / ".ops" / "budget_ledger.db"
        with BudgetLedger(uncfg_db, default_cap_usd=None, seed_default_caps=False) as uncfg:
            with pytest.raises(InsufficientBudgetError, match="No budget cap configured"):
                uncfg.commit("rot-uncfg", 100.0, reconcile_missing_scope="unconfigured_scope")

        # P1 #3: Sibling commit preserves owner's persisted default cap ($10, not sibling's $100)
        h_cap = primary_ledger.reserve("agent-cap", "scope_policy", 1.0, lease_ttl_s=300.0)
        with pytest.raises(InsufficientBudgetError):
            wt_b_ledger.commit(h_cap.reservation_id, 20.0)
        assert primary_ledger.current_spend("scope_policy") == pytest.approx(0.0)
        assert primary_ledger.active_reserved("scope_policy") == pytest.approx(1.0)

        # P1 #4: Unreadable peer DB refuses to reconcile duplicate local charge
        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        real_connect = sqlite3.connect

        def _fake_connect(target: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(str(target)).resolve() == primary_db.resolve():
                return _boom()
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _fake_connect)
        with pytest.raises(sqlite3.OperationalError, match="peer ledger unreadable"):
            wt_a_ledger.commit(
                h_cap.reservation_id, 1.0, reconcile_missing_scope="scope_policy"
            )
        monkeypatch.setattr(sqlite3, "connect", real_connect)
        assert wt_a_ledger.current_spend("scope_policy") == pytest.approx(0.0)

        # P1 #5: Expired/reaped peer reservation stays EXPIRED ($0 spend) across worktrees
        h_exp = primary_ledger.reserve("agent-exp", "scope_exp", 1.0, lease_ttl_s=1.0, now=100.0)
        assert primary_ledger.reap_expired("scope_exp", now=200.0) == 1
        with pytest.raises(ReservationStateError, match="EXPIRED"):
            wt_b_ledger.commit(h_exp.reservation_id, 1.0, now=200.0)
        assert primary_ledger.current_spend("scope_exp") == pytest.approx(0.0)


@pytest.mark.parametrize(
    "provenance",
    [
        PROVENANCE_SYNTHETIC,
        "dry_run",
        "fixture",
        None,
        {},
        {"source": "fixture"},
        {"source": PROVENANCE_LIVE, "dry_run": True},
    ],
)
def test_non_live_provenance_never_promoted_to_live(tmp_path: Path, provenance: Any) -> None:
    repo = tmp_path / "non_live_repo"
    (repo / ".ops").mkdir(parents=True)
    evt = record_capability_event(
        repo,
        stage="invoked",
        capability_id="organ:test_probe",
        execution_id="exec-non-live",
        provenance=provenance,
    )
    assert isinstance(evt["provenance"], str)
    assert is_live_event(evt) is False

    norm = normalize_ledger_record(
        {
            "capability_id": "organ:test_probe",
            "state": "effective",
            "provenance": provenance,
            "detail": {"saved_ms": 10},
        }
    )
    assert isinstance(norm["provenance"], str)
    assert is_live_event(norm) is False
