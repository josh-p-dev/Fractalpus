"""Tests for .ops root anchoring, RPC plumbing suppression, LF endings, and 5 MiB rotation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.effective_work import (
    LEDGER_PREV_FILENAME,
    MAX_LEDGER_BYTES,
    anchor_ops_dir,
    rotate_ledger_if_needed,
    should_suppress_plumbing_event,
    upsert_integration_backlog,
)
from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    record_organ_activation,
    resolve_ledger_path,
)


def test_anchor_ops_dir_collapses_nested_ops_to_outermost(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    nested = repo / ".ops" / "shifts" / "wave10" / "child" / ".ops"
    anchored = anchor_ops_dir(nested)
    assert anchored == (repo / ".ops").resolve()


def test_anchor_ops_dir_anchors_to_git_root_when_no_ops_ancestor(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    subdir = repo / "src" / "pkg"
    subdir.mkdir(parents=True)
    assert anchor_ops_dir(subdir) == (repo / ".ops").resolve()


def test_anchor_ops_dir_supports_git_worktree_file(tmp_path: Path) -> None:
    wt = tmp_path / "repo-wt"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n", encoding="utf-8")
    subdir = wt / "nested" / "dir"
    subdir.mkdir(parents=True)
    assert anchor_ops_dir(subdir) == (wt / ".ops").resolve()


def test_resolve_ledger_path_never_creates_nested_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    deep_ops = repo / ".ops" / "shifts" / "wave10" / ".ops"

    assert resolve_ledger_path(ops_dir=deep_ops) == (repo / ".ops" / LEDGER_FILENAME).resolve()
    assert resolve_ledger_path(repo_root=repo / ".ops" / "shifts" / "wave10") == (
        repo / ".ops" / LEDGER_FILENAME
    ).resolve()

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(deep_ops))
    assert resolve_ledger_path() == (repo / ".ops" / LEDGER_FILENAME).resolve()


def test_high_frequency_plumbing_successes_are_suppressed_while_failures_log(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / "repo" / ".ops"
    ops_dir.mkdir(parents=True)

    # 1. Successful high-frequency RPC/permit plumbing -> suppressed
    assert (
        record_organ_activation(
            "infra.resilience",
            phase="infra:acquire_permit",
            invoked=True,
            effective=False,
            detail={"circuit": "cs", "state": "closed", "plumbing": True},
            ops_dir=ops_dir,
        )
        is None
    )
    assert (
        record_organ_activation(
            "infra.resilience",
            phase="infra:record_success",
            invoked=True,
            effective=False,
            detail={"circuit": "cs", "transitioned": False},
            ops_dir=ops_dir,
        )
        is None
    )
    assert (
        record_organ_activation(
            "bus_cells.cs_transport_cell",
            phase="bus_cells:call_cs",
            invoked=True,
            effective=True,
            detail={"method": "SendMessage"},
            ops_dir=ops_dir,
        )
        is None
    )

    ledger = ops_dir / LEDGER_FILENAME
    assert not ledger.exists()

    # 2. Denied permit / circuit breaker open -> MUST be logged
    denied = record_organ_activation(
        "infra.resilience",
        phase="infra:acquire_permit",
        invoked=True,
        effective=False,
        detail={"circuit": "cs", "state": "open", "reason": "circuit_open"},
        decision_effect={
            "behavioral_delta": {"after": "denied:circuit_open"},
        },
        ops_dir=ops_dir,
    )
    assert denied is not None

    # 3. Circuit breaker recovery transition (HALF_OPEN -> CLOSED) -> MUST be logged
    recovered = record_organ_activation(
        "infra.resilience",
        phase="infra:record_success",
        invoked=True,
        effective=True,
        detail={"circuit": "cs", "transitioned": True},
        ops_dir=ops_dir,
    )
    assert recovered is not None

    # 4. Failed call_cs RPC -> MUST be logged
    failed_rpc = record_organ_activation(
        "bus_cells.cs_transport_cell",
        phase="bus_cells:call_cs",
        invoked=True,
        effective=False,
        detail={"method": "SendMessage", "error_type": "TimeoutError", "crashed": True},
        ops_dir=ops_dir,
    )
    assert failed_rpc is not None

    # 5. Non-plumbing organs -> MUST always log
    normal = record_organ_activation(
        "smartscripts.router",
        phase="runtime",
        invoked=True,
        effective=False,
        ops_dir=ops_dir,
    )
    assert normal is not None

    lines = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) >= 4
    phases = [row["phase"] for row in lines]
    assert "infra:acquire_permit" in phases
    assert "infra:record_success" in phases
    assert "bus_cells:call_cs" in phases
    assert "runtime" in phases


def test_should_suppress_plumbing_event_preserves_failure_signals() -> None:
    assert should_suppress_plumbing_event("infra:acquire_permit", "invoked", detail={"state": "closed"})
    assert should_suppress_plumbing_event("infra:record_success", "effective", detail={"transitioned": False})
    assert should_suppress_plumbing_event("bus_cells:call_cs", "effective", detail={"method": "Ping"})

    assert not should_suppress_plumbing_event(
        "infra:acquire_permit", "invoked", detail={"state": "open"}
    )
    assert not should_suppress_plumbing_event(
        "infra:acquire_permit",
        "invoked",
        decision_effect={"behavioral_delta": {"after": "denied:cooldown"}},
    )
    assert not should_suppress_plumbing_event(
        "infra:record_success", "effective", detail={"transitioned": True}
    )
    assert not should_suppress_plumbing_event(
        "bus_cells:call_cs", "invoked", detail={"crashed": True}
    )
    assert not should_suppress_plumbing_event(
        "bus_cells:call_cs", "invoked", detail={"error_type": "URLError"}
    )
    assert not should_suppress_plumbing_event("runtime", "invoked")


def test_ledger_and_backlog_writes_are_lf_only_zero_crlf(tmp_path: Path) -> None:
    ops_dir = tmp_path / "repo" / ".ops"
    ops_dir.mkdir(parents=True)

    record_organ_activation(
        "smartscripts.router",
        phase="runtime",
        invoked=True,
        effective=False,
        ops_dir=ops_dir,
    )
    ledger_bytes = (ops_dir / LEDGER_FILENAME).read_bytes()
    assert b"\r\n" not in ledger_bytes
    assert b"\n" in ledger_bytes

    res = upsert_integration_backlog(
        ops_dir,
        [{"item_id": "organ.demo", "reason": "lf_check"}],
        source="pytest",
    )
    backlog_bytes = Path(res["path"]).read_bytes()
    assert b"\r\n" not in backlog_bytes
    assert b"\n" in backlog_bytes


def test_rotate_ledger_at_5mib_threshold(tmp_path: Path) -> None:
    ops_dir = tmp_path / "repo" / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = ops_dir / LEDGER_FILENAME
    prev = ops_dir / LEDGER_PREV_FILENAME

    # Below threshold -> no rotation
    ledger.write_bytes(b'{"a":1}\n')
    assert not rotate_ledger_if_needed(ledger)
    assert not prev.exists()

    # At/above 5 MiB -> rotates cleanly to capability_ledger.prev.jsonl
    assert MAX_LEDGER_BYTES == 5 * 1024 * 1024
    ledger.write_bytes(b"x" * (MAX_LEDGER_BYTES + 1))
    assert rotate_ledger_if_needed(ledger)
    assert prev.exists()
    assert prev.stat().st_size == MAX_LEDGER_BYTES + 1
    assert not ledger.exists()

    # Writing a new event creates a fresh ledger while preserving prev
    record_organ_activation(
        "smartscripts.router",
        phase="runtime",
        invoked=True,
        effective=False,
        ops_dir=ops_dir,
    )
    assert ledger.exists()
    assert ledger.stat().st_size < MAX_LEDGER_BYTES
    assert prev.exists()
