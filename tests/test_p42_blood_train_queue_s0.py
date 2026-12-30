"""Live-dispatched tests for Pure-Blood S0 train_queue_s0 merge-train & PR lease arbitration."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.autopilot.merge_train_v2 import (
    PREligibilityResult,
    TrainQueueS0Receipt,
    order_disjoint_prs,
    order_disjoint_prs_with_receipt,
    resolve_train_queue_s0_binary,
)
from fractalpus.autopilot.pr_lease_registry import (
    LeaseArbitrationDecision,
    LeaseArbitrationReceipt,
    PRLeaseRegistry,
    arbitrate_pr_leases,
    handoff_lease,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_pr(
    pr_number: int,
    files: tuple[str, ...],
    created_at: str = "2026-01-01T00:00:00Z",
) -> PREligibilityResult:
    return PREligibilityResult(
        pr_number=pr_number,
        head_ref=f"feat/pr-{pr_number}",
        eligible=True,
        reason="eligible",
        files=files,
        created_at=created_at,
        title=f"PR #{pr_number}",
        head_sha=f"{pr_number:040x}",
        ci_green=True,
    )


def _normalize_order_result(
    selected: list[PREligibilityResult],
    deferred: list[tuple[PREligibilityResult, list[str]]],
    waves: list[list[PREligibilityResult]],
) -> tuple[list[int], list[tuple[int, list[str]]], list[list[int]]]:
    return (
        [pr.pr_number for pr in selected],
        [(pr.pr_number, list(ov)) for pr, ov in deferred],
        [[pr.pr_number for pr in wave] for wave in waves],
    )


def _normalize_decisions(decisions: list[LeaseArbitrationDecision]) -> list[dict[str, object]]:
    return [d.to_dict() for d in decisions]


# ---------------------------------------------------------------------------
# 1. Binary resolution
# ---------------------------------------------------------------------------


def test_resolve_train_queue_s0_binary_locates_compiled_exe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    resolved = resolve_train_queue_s0_binary(repo_root=REPO_ROOT)
    if resolved is not None:
        assert resolved.is_file()
        assert resolved.name in {"train_queue_s0.exe", "train_queue_s0"}
        assert "train_queue_s0" in str(resolved)
    else:
        # Python-only CI runner without compiled Blood binary: verify repo_root discovery path
        stub_dir = tmp_path / "fractalpus-native" / "train_queue_s0"
        stub_dir.mkdir(parents=True)
        stub_bin = stub_dir / "train_queue_s0"
        stub_bin.write_bytes(b"stub")
        found = resolve_train_queue_s0_binary(repo_root=tmp_path)
        assert found == stub_bin.resolve()


def test_resolve_train_queue_s0_binary_honors_env_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom_bin = tmp_path / "custom_train_queue_s0.exe"
    custom_bin.write_bytes(b"placeholder")
    monkeypatch.setenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", str(custom_bin))

    resolved = resolve_train_queue_s0_binary(repo_root=REPO_ROOT)
    assert resolved == custom_bin.resolve()


def test_resolve_train_queue_s0_binary_ignores_nonexistent_env_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does_not_exist" / "train_queue_s0.exe"
    monkeypatch.setenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", str(missing))

    resolved = resolve_train_queue_s0_binary(repo_root=REPO_ROOT)
    assert resolved != missing
    if resolved is not None:
        assert resolved.is_file()
    else:
        stub_dir = tmp_path / "repo" / "fractalpus-native" / "train_queue_s0"
        stub_dir.mkdir(parents=True)
        stub_bin = stub_dir / "train_queue_s0"
        stub_bin.write_bytes(b"stub")
        found = resolve_train_queue_s0_binary(repo_root=tmp_path / "repo")
        assert found == stub_bin.resolve()


# ---------------------------------------------------------------------------
# 2. order_disjoint_prs_with_receipt & order_disjoint_prs
# ---------------------------------------------------------------------------


def test_order_disjoint_prs_priority_and_tie_breaking_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    prs = [
        _make_pr(104, ("src/d.py",), created_at="2026-01-01T00:00:02Z"),
        _make_pr(102, ("src/b.py",), created_at="2026-01-01T00:00:01Z"),
        _make_pr(101, ("src/a.py",), created_at="2026-01-01T00:00:01Z"),
        _make_pr(103, ("src/c.py",), created_at="2026-01-01T00:00:03Z"),
    ]
    priorities = {103: 10, 104: 5, 101: 0, 102: 0}

    sel_s0, def_s0, waves_s0, rec_s0 = order_disjoint_prs_with_receipt(
        prs, priorities=priorities, repo_root=REPO_ROOT, force_python=False
    )
    sel_py, def_py, waves_py, rec_py = order_disjoint_prs_with_receipt(
        prs, priorities=priorities, repo_root=REPO_ROOT, force_python=True
    )

    has_bin = resolve_train_queue_s0_binary(repo_root=REPO_ROOT) is not None
    assert isinstance(rec_s0, TrainQueueS0Receipt)
    assert rec_s0.operation == "order"
    assert rec_s0.latency_ms >= 0.0
    assert rec_s0.pr_count == 4
    assert rec_s0.wave_count == 1
    if has_bin:
        assert rec_s0.backend == "blood_s0"
        assert rec_s0.fallback_reason == ""
        assert Path(rec_s0.binary_path).is_file()
        assert rec_s0.to_dict()["backend"] == "blood_s0"
    else:
        assert rec_s0.backend == "python_fallback"
        assert rec_s0.fallback_reason != ""

    assert rec_py.backend == "python_fallback"
    assert rec_py.latency_ms >= 0.0
    assert rec_py.fallback_reason == "force_python"

    # Expected order: PR 103 (prio 10), PR 104 (prio 5), PR 101 (prio 0, oldest, lower PR#), PR 102
    assert [p.pr_number for p in sel_s0] == [103, 104, 101, 102]
    assert def_s0 == []
    assert [[p.pr_number for p in w] for w in waves_s0] == [[103, 104, 101, 102]]
    assert _normalize_order_result(sel_s0, def_s0, waves_s0) == _normalize_order_result(
        sel_py, def_py, waves_py
    )


def test_order_disjoint_prs_exact_and_glob_overlaps_and_waves_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    prs = [
        _make_pr(201, ("fractalpus/core/a.py", "fractalpus/core/shared.py"), "2026-01-01T00:00:01Z"),
        _make_pr(202, ("fractalpus/core/shared.py", "fractalpus/core/b.py"), "2026-01-01T00:00:02Z"),
        _make_pr(203, ("fractalpus/ui/app.py",), "2026-01-01T00:00:03Z"),
        _make_pr(204, ("fractalpus/core/*.py",), "2026-01-01T00:00:04Z"),
        _make_pr(205, ("fractalpus/ui/ap?.py",), "2026-01-01T00:00:05Z"),
        _make_pr(206, ("fractalpus/ui/**",), "2026-01-01T00:00:06Z"),
    ]

    sel_s0, def_s0, waves_s0, rec_s0 = order_disjoint_prs_with_receipt(
        prs, repo_root=REPO_ROOT, force_python=False
    )
    sel_py, def_py, waves_py, rec_py = order_disjoint_prs_with_receipt(
        prs, repo_root=REPO_ROOT, force_python=True
    )

    has_bin = resolve_train_queue_s0_binary(repo_root=REPO_ROOT) is not None
    assert rec_s0.backend == ("blood_s0" if has_bin else "python_fallback")
    assert rec_py.backend == "python_fallback"
    assert rec_s0.latency_ms >= 0.0
    assert rec_s0.wave_count >= 2

    # Wave 0 selects disjoint PR 201 and PR 203; PRs 202, 204, 205, 206 are deferred
    assert [p.pr_number for p in sel_s0] == [201, 203]
    deferred_map = {pr.pr_number: ov for pr, ov in def_s0}
    assert deferred_map[202] == ["fractalpus/core/shared.py"]
    assert deferred_map[204] == ["fractalpus/core/*.py"]
    assert deferred_map[205] == ["fractalpus/ui/ap?.py"]
    assert deferred_map[206] == ["fractalpus/ui/**"]

    # Overlap lists are sorted and waves cover every PR
    for _pr, ov in def_s0:
        assert ov == sorted(ov)
    all_wave_prs = [p.pr_number for wave in waves_s0 for p in wave]
    assert sorted(all_wave_prs) == [201, 202, 203, 204, 205, 206]

    assert _normalize_order_result(sel_s0, def_s0, waves_s0) == _normalize_order_result(
        sel_py, def_py, waves_py
    )


def test_order_disjoint_prs_wrapper_delegates_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    prs = [
        _make_pr(301, ("pkg/alpha.py",), "2026-01-01T00:00:01Z"),
        _make_pr(302, ("pkg/alpha.py", "pkg/beta.py"), "2026-01-01T00:00:02Z"),
        _make_pr(303, ("pkg/gamma.py",), "2026-01-01T00:00:03Z"),
    ]
    selected, deferred = order_disjoint_prs(prs)
    assert [p.pr_number for p in selected] == [301, 303]
    assert [(p.pr_number, ov) for p, ov in deferred] == [(302, ["pkg/alpha.py"])]


def test_order_disjoint_prs_clean_fallback_on_unrunnable_or_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    prs = [
        _make_pr(401, ("a.py",), "2026-01-01T00:00:01Z"),
        _make_pr(402, ("a.py",), "2026-01-01T00:00:02Z"),
    ]

    # Case A: FRACTALPUS_TRAIN_QUEUE_S0_BIN points to a non-executable dummy file -> live fallback
    bogus_bin = tmp_path / "not_a_binary.txt"
    bogus_bin.write_text("not executable", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", str(bogus_bin))

    sel_a, def_a, waves_a, rec_a = order_disjoint_prs_with_receipt(prs, repo_root=tmp_path)
    assert rec_a.backend == "python_fallback"
    assert rec_a.fallback_reason != ""
    assert [p.pr_number for p in sel_a] == [401]
    assert [(p.pr_number, ov) for p, ov in def_a] == [(402, ["a.py"])]
    assert [[p.pr_number for p in w] for w in waves_a] == [[401], [402]]

    # Case B: FRACTALPUS_TRAIN_QUEUE_S0_BIN points to a nonexistent path and resolver finds nothing
    missing_bin = tmp_path / "missing_dir" / "train_queue_s0.exe"
    monkeypatch.setenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", str(missing_bin))
    monkeypatch.setattr(
        "fractalpus.autopilot.merge_train_v2.resolve_train_queue_s0_binary",
        lambda repo_root=None: None,
    )

    sel_b, def_b, waves_b, rec_b = order_disjoint_prs_with_receipt(prs, repo_root=tmp_path)
    assert rec_b.backend == "python_fallback"
    assert rec_b.fallback_reason == "binary_not_found"
    assert _normalize_order_result(sel_b, def_b, waves_b) == _normalize_order_result(
        sel_a, def_a, waves_a
    )


# ---------------------------------------------------------------------------
# 3. PRLeaseRegistry.arbitrate_pr_leases, arbitrate_pr_leases & handoff_lease
# ---------------------------------------------------------------------------


def test_arbitrate_pr_leases_disjoint_glob_conflict_renew_reclaim_handoff_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    now = 1_700_000_000.0
    reg = PRLeaseRegistry(leases_dir=tmp_path / "leases", clock=lambda: now)

    # Active lease on PR 10 (owned by shard-a, owns fractalpus/core/*)
    claim_10 = reg.claim_pr(
        10,
        "shard-a",
        conversation_id="conv-a",
        ttl_sec=300.0,
        metadata={"owned_globs": ["fractalpus/core/*"]},
    )
    assert claim_10.acquired

    # Active lease on PR 11 (owned by shard-b, owns docs/guide.md) — will be handed off
    claim_11 = reg.claim_pr(
        11,
        "shard-b",
        conversation_id="conv-b",
        ttl_sec=300.0,
        metadata={"owned_globs": ["docs/guide.md"]},
    )
    assert claim_11.acquired

    # Active lease on PR 12 (owned by shard-c) — will be denied to shard-d
    claim_12 = reg.claim_pr(
        12,
        "shard-c",
        conversation_id="conv-c",
        ttl_sec=300.0,
        metadata={"owned_globs": ["scripts/deploy.py"]},
    )
    assert claim_12.acquired

    # Stale/expired lease on PR 13 (expired before `now`)
    reg_old = PRLeaseRegistry(leases_dir=tmp_path / "leases", clock=lambda: now - 500.0)
    claim_13 = reg_old.claim_pr(
        13,
        "shard-old",
        conversation_id="conv-old",
        ttl_sec=60.0,
        metadata={"owned_globs": ["tests/stale.py"]},
    )
    assert claim_13.acquired

    requests = [
        # Same-shard renewal on PR 10
        {"pr_number": 10, "shard_id": "shard-a", "owned_globs": ["fractalpus/core/*"], "priority": 5},
        # Token-verified handoff on PR 11 to shard-e
        {
            "pr_number": 11,
            "shard_id": "shard-e",
            "owned_globs": ["docs/guide.md"],
            "priority": 5,
            "handoff_from_token": claim_11.lease_token,
        },
        # Already-leased denial on PR 12 for shard-d
        {"pr_number": 12, "shard_id": "shard-d", "owned_globs": ["scripts/deploy.py"], "priority": 5},
        # Stale lease reclamation on PR 13 for shard-f
        {"pr_number": 13, "shard_id": "shard-f", "owned_globs": ["tests/stale.py"], "priority": 4},
        # Disjoint grant on PR 14
        {"pr_number": 14, "shard_id": "shard-g", "owned_globs": ["fractalpus/ui/*"], "priority": 3},
        # Glob conflict against active lease PR 10 (fractalpus/core/*)
        {"pr_number": 15, "shard_id": "shard-h", "owned_globs": ["fractalpus/core/engine.py"], "priority": 2},
        # Glob conflict against earlier granted request PR 14 (fractalpus/ui/*)
        {"pr_number": 16, "shard_id": "shard-i", "owned_globs": ["fractalpus/ui/view.py"], "priority": 1},
    ]

    rec_s0 = reg.arbitrate_pr_leases(requests, now=now, force_python=False)
    rec_py = reg.arbitrate_pr_leases(requests, now=now, force_python=True)

    has_bin = resolve_train_queue_s0_binary(repo_root=REPO_ROOT) is not None
    assert isinstance(rec_s0, LeaseArbitrationReceipt)
    assert rec_s0.latency_ms >= 0.0
    if has_bin:
        assert rec_s0.backend == "blood_s0"
        assert rec_s0.fallback_reason == ""
        assert Path(rec_s0.binary_path).is_file()
        assert rec_s0.to_dict()["backend"] == "blood_s0"
    else:
        assert rec_s0.backend == "python_fallback"
        assert rec_s0.fallback_reason != ""

    assert rec_py.backend == "python_fallback"
    assert rec_py.latency_ms >= 0.0

    # 100% parity between blood_s0 and python_fallback
    assert _normalize_decisions(rec_s0.decisions) == _normalize_decisions(rec_py.decisions)

    by_pr = {d.pr_number: d for d in rec_s0.decisions}
    assert by_pr[10].granted is True and by_pr[10].action == "renew"
    assert by_pr[11].granted is True and by_pr[11].action == "handoff"
    assert by_pr[12].granted is False and by_pr[12].reason == "already_leased" and by_pr[12].conflict_pr == 12
    assert by_pr[13].granted is True and by_pr[13].action == "reclaim_stale"
    assert by_pr[14].granted is True and by_pr[14].action == "grant"
    assert by_pr[15].granted is False
    assert by_pr[15].reason == "glob_conflict"
    assert by_pr[15].conflict_pr == 10
    assert by_pr[15].conflicting_globs == ["fractalpus/core/engine.py"]
    assert by_pr[16].granted is False
    assert by_pr[16].reason == "glob_conflict"
    assert by_pr[16].conflict_pr == 14
    assert by_pr[16].conflicting_globs == ["fractalpus/ui/view.py"]


def test_module_level_arbitrate_pr_leases_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("FRACTALPUS_TRAIN_QUEUE_S0_BIN", raising=False)
    leases_dir = tmp_path / "mod_leases"
    requests = [
        {"pr_number": 51, "shard_id": "shard-1", "owned_globs": ["src/mod_a.py"], "priority": 2},
        {"pr_number": 52, "shard_id": "shard-2", "owned_globs": ["src/mod_b.py"], "priority": 1},
    ]

    rec_s0 = arbitrate_pr_leases(requests, leases_dir=leases_dir, force_python=False)
    rec_py = arbitrate_pr_leases(requests, leases_dir=leases_dir, force_python=True)

    has_bin = resolve_train_queue_s0_binary(repo_root=REPO_ROOT) is not None
    assert rec_s0.backend == ("blood_s0" if has_bin else "python_fallback")
    assert rec_py.backend == "python_fallback"
    assert _normalize_decisions(rec_s0.decisions) == _normalize_decisions(rec_py.decisions)
    assert all(d.granted and d.action == "grant" for d in rec_s0.decisions)


def test_atomic_handoff_lease_valid_and_mismatched_token(tmp_path: Path) -> None:
    leases_dir = tmp_path / "handoff_leases"
    reg = PRLeaseRegistry(leases_dir=leases_dir)

    initial = reg.claim_pr(
        77,
        "shard-origin",
        conversation_id="conv-origin",
        ttl_sec=300.0,
        metadata={"owned_globs": ["pkg/a.py"]},
    )
    assert initial.acquired
    original_token = initial.lease_token

    # Reject mismatched token
    bad = reg.handoff_lease(
        77,
        from_token="wrong-token-value",
        to_shard_id="shard-next",
        to_conversation_id="conv-next",
    )
    assert bad.acquired is False
    assert bad.reason == "token_mismatch"
    assert bad.holder is not None
    assert bad.holder.shard_id == "shard-origin"

    # Succeed with valid token via PRLeaseRegistry.handoff_lease
    ok = reg.handoff_lease(
        77,
        from_token=original_token,
        to_shard_id="shard-next",
        to_conversation_id="conv-next",
        ttl_sec=600.0,
        owned_globs=["pkg/a.py", "pkg/b.py"],
    )
    assert ok.acquired is True
    assert ok.reason == "handed_off"
    assert ok.lease is not None
    assert ok.lease.shard_id == "shard-next"
    assert ok.lease.conversation_id == "conv-next"
    assert ok.lease_token != original_token
    assert ok.lease.metadata["owned_globs"] == ["pkg/a.py", "pkg/b.py"]
    assert ok.lease.metadata["handed_off_from"] == "shard-origin"

    # Old token is now rejected on subsequent module-level handoff_lease
    stale_attempt = handoff_lease(
        77,
        from_token=original_token,
        to_shard_id="shard-third",
        to_conversation_id="conv-third",
        leases_dir=leases_dir,
    )
    assert stale_attempt.acquired is False
    assert stale_attempt.reason == "token_mismatch"
