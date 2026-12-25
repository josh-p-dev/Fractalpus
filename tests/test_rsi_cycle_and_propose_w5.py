"""Wave 5 regression tests for RSI cycle (#1628) and propose/synth/merge (#1585).

All tests execute against isolated ``tmp_path`` sandboxes so zero live repo or
``.ops/`` state is mutated.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.rsi import anomaly_and_synthesis as synth_mod  # noqa: E402
from fractalpus.rsi import loop as loop_mod  # noqa: E402
from fractalpus.rsi.events import default_events_path, read_events  # noqa: E402
from fractalpus.rsi.reflective_mutator import (  # noqa: E402
    ReflectiveCandidate,
    _merge_contents_no_conflict,
    gepa_merge,
)


def _run_rsi_cli(
    *args: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.rsi", *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _make_anomaly(event_type: str = "step_budget_spike") -> synth_mod.AnomalyEvent:
    return synth_mod.AnomalyEvent(
        event_type=event_type,
        count=7,
        window_s=60.0,
        baseline_mode="fallback",
        score=3.5,
        threshold=3.0,
        timestamp=time.time(),
        message="synthetic wave 5 anomaly",
    )


def _make_candidate(
    candidate_id: str,
    content: str,
    *,
    target_path: str = "pcp/roles/l3.md",
    mast_codes: tuple[str, ...] = (),
    verified_pass_rate: float = 0.8,
    coordinator_steps: float = 10.0,
) -> ReflectiveCandidate:
    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=(),
        target_path=target_path,
        content=content,
        metrics={
            "verified_pass_rate": verified_pass_rate,
            "coordinator_steps": coordinator_steps,
            "char_budget": float(len(content)),
        },
        diff_text="",
        rationale=f"candidate {candidate_id}",
        mast_codes=mast_codes,
    )


# ---------------------------------------------------------------------------
# 1. run_cycle + _emit_rsi_event (#1628)
# ---------------------------------------------------------------------------


def test_run_cycle_exported_in_all() -> None:
    assert "run_cycle" in loop_mod.__all__
    assert callable(loop_mod.run_cycle)


def test_emit_rsi_event_persists_and_deduplicates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    payload: dict[str, Any] = {"cycle_id": "cycle-w5-1", "count": 3}

    loop_mod._emit_rsi_event(
        ops_dir,
        "rsi.test_emit",
        payload,
        source="rsi.loop.unit_test",
        idempotency_key="w5-dedup-key-1",
    )
    # Emit again with the same idempotency key; should deduplicate.
    loop_mod._emit_rsi_event(
        ops_dir,
        "rsi.test_emit",
        {"cycle_id": "cycle-w5-1", "count": 99},
        source="rsi.loop.unit_test",
        idempotency_key="w5-dedup-key-1",
    )
    # Emit with a different idempotency key; should persist.
    loop_mod._emit_rsi_event(
        ops_dir,
        "rsi.test_emit",
        {"cycle_id": "cycle-w5-2", "count": 4},
        source="rsi.loop.unit_test",
        idempotency_key="w5-dedup-key-2",
    )

    events = read_events(ops_dir, event_filter="rsi.test_emit")
    assert len(events) == 2
    first, second = events
    assert first["source"] == "rsi.loop.unit_test"
    assert first["idempotency_key"] == "w5-dedup-key-1"
    assert first["payload"] == payload
    assert second["idempotency_key"] == "w5-dedup-key-2"
    assert second["payload"] == {"cycle_id": "cycle-w5-2", "count": 4}


def test_run_cycle_fresh_empty_repo_emits_cycle_completed(tmp_path: Path) -> None:
    repo_root = tmp_path / "fresh_repo"
    repo_root.mkdir()
    ops_dir = repo_root / ".ops"
    assert not ops_dir.exists()

    result = loop_mod.run_cycle(ops_dir=ops_dir, repo_root=repo_root, wave_id="w5-unit")

    assert result["status"] == "completed"
    assert result["auto_merge"] is False
    assert result["dry_run"] is False
    assert result["wave_id"] == "w5-unit"
    assert result["snapshot_id"]
    assert isinstance(result["harvest"], dict)
    assert isinstance(result["proposals_count"], int)
    assert isinstance(result["report"], dict)
    assert result["report"]["auto_merge"] is False

    events_path = default_events_path(ops_dir)
    assert events_path.is_file()
    events = read_events(ops_dir, event_filter="rsi.cycle_completed")
    assert len(events) == 1
    evt = events[0]
    assert evt["source"] == "rsi.loop.run_cycle"
    assert evt["idempotency_key"] == f"cycle:{result['snapshot_id']}"
    assert evt["payload"]["cycle_id"] == result["cycle_id"]
    assert evt["payload"]["snapshot_id"] == result["snapshot_id"]
    assert evt["payload"]["status"] == "completed"
    assert evt["payload"]["auto_merge"] is False


def test_run_cycle_dry_run_creates_zero_files_under_ops(tmp_path: Path) -> None:
    repo_root = tmp_path / "dry_repo"
    repo_root.mkdir()
    ops_dir = repo_root / ".ops"

    result = loop_mod.run_cycle(
        ops_dir=ops_dir,
        repo_root=repo_root,
        wave_id="w5-dry",
        dry_run=True,
    )

    assert result["status"] == "dry_run"
    assert result["dry_run"] is True
    assert result["auto_merge"] is False
    assert result["snapshot_id"]
    assert isinstance(result["harvest"], dict)
    assert not default_events_path(ops_dir).exists()
    assert not (ops_dir / "rsi" / "harvest_cursor.json").exists()
    created_files = [p for p in ops_dir.rglob("*") if p.is_file()] if ops_dir.exists() else []
    assert created_files == []


def test_cli_cycle_json_and_text_in_fresh_empty_repo(tmp_path: Path) -> None:
    repo_root = tmp_path / "cli_repo"
    repo_root.mkdir()
    ops_dir = repo_root / ".ops"

    proc_json = _run_rsi_cli(
        "cycle",
        "--json",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        cwd=repo_root,
    )
    assert proc_json.returncode == 0, proc_json.stderr or proc_json.stdout
    data = json.loads(proc_json.stdout)
    assert data["ok"] is True
    assert data["command"] == "cycle"
    res = data["result"]
    assert res["status"] == "completed"
    assert res["auto_merge"] is False
    assert res["snapshot_id"]
    assert isinstance(res["harvest"], dict)
    assert isinstance(res["proposals_count"], int)

    events = read_events(ops_dir, event_filter="rsi.cycle_completed")
    assert len(events) >= 1
    assert any(e["payload"]["snapshot_id"] == res["snapshot_id"] for e in events)

    proc_text = _run_rsi_cli(
        "cycle",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        cwd=repo_root,
    )
    assert proc_text.returncode == 0, proc_text.stderr or proc_text.stdout
    text_out = proc_text.stdout.strip()
    assert text_out
    assert not text_out.startswith("{"), f"Expected text summary, got JSON: {text_out!r}"
    assert "cycle completed" in text_out
    assert "snapshot_id=" in text_out
    assert "proposals=" in text_out


def test_cli_cycle_dry_run_creates_zero_files_under_ops(tmp_path: Path) -> None:
    repo_root = tmp_path / "cli_dry_repo"
    repo_root.mkdir()
    ops_dir = repo_root / ".ops"

    proc = _run_rsi_cli(
        "cycle",
        "--dry-run",
        "--json",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        cwd=repo_root,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["command"] == "cycle"
    res = data["result"]
    assert res["dry_run"] is True
    assert res["status"] == "dry_run"
    assert res["auto_merge"] is False

    assert not default_events_path(ops_dir).exists()
    assert not (ops_dir / "rsi" / "harvest_cursor.json").exists()
    created_files = [p for p in ops_dir.rglob("*") if p.is_file()] if ops_dir.exists() else []
    assert created_files == []


# ---------------------------------------------------------------------------
# 2. Wheel packaging & isolated `python -I` import test (#1628)
# ---------------------------------------------------------------------------


def test_loop_isolated_python_I_without_benchmarks_or_scripts(tmp_path: Path) -> None:
    site_pkg = tmp_path / "isolated_site"
    pkg_dst = site_pkg / "fractalpus"
    shutil.copytree(
        REPO_ROOT / "fractalpus",
        pkg_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    assert not (site_pkg / "benchmarks").exists()
    assert not (site_pkg / "scripts").exists()

    empty_repo = tmp_path / "empty_consumer"
    empty_repo.mkdir()
    ops_dir = empty_repo / ".ops"

    probe_code = f"""
import json, sys
from pathlib import Path

class _BlockDevOnly:
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".")[0]
        if top in ("benchmarks", "scripts"):
            raise ModuleNotFoundError(f"blocked dev-only package: {{fullname}}")
        return None

sys.meta_path.insert(0, _BlockDevOnly())
sys.path.insert(0, {str(site_pkg)!r})

from fractalpus.rsi import loop
assert "run_cycle" in loop.__all__
assert loop.AnchoredCoevolutionForge is None
assert loop.AnchorOracleSpec is None

res = loop.run_cycle(ops_dir=Path({str(ops_dir)!r}), repo_root=Path({str(empty_repo)!r}), dry_run=True)
print(json.dumps({{
    "status": res["status"],
    "dry_run": res["dry_run"],
    "auto_merge": res["auto_merge"],
    "has_snapshot_id": bool(res.get("snapshot_id")),
}}))
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() != "PYTHONPATH"
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe_code],
        cwd=str(empty_repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout.strip())
    assert payload == {
        "status": "dry_run",
        "dry_run": True,
        "auto_merge": False,
        "has_snapshot_id": True,
    }
    created_files = [p for p in ops_dir.rglob("*") if p.is_file()] if ops_dir.exists() else []
    assert created_files == []


# ---------------------------------------------------------------------------
# 3. Positive `rsi propose` audit + --dry-run (#1585)
# ---------------------------------------------------------------------------


def test_cli_propose_allowed_with_ops_dir_emits_audit_event(tmp_path: Path) -> None:
    repo_root = tmp_path / "propose_repo"
    repo_root.mkdir()
    ops_dir = tmp_path / "propose_ops"

    proc = _run_rsi_cli(
        "propose",
        "--surface",
        "pcp_rules",
        "--target",
        "pcp/roles/l3.md",
        "--tier",
        "1",
        "--rationale",
        "add concise verification rule",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        "--json",
        cwd=repo_root,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["command"] == "propose"
    assert data["immutable_check"] == "allowed"
    assert data["audit_event_emitted"] is True
    assert data["dry_run"] is False

    events = read_events(ops_dir, event_filter="rsi.mutation_proposed")
    assert len(events) == 1
    evt = events[0]
    assert evt["source"] == "rsi.cli.propose"
    assert evt["payload"] == {
        "mutation_id": data["mutation_id"],
        "surface": "pcp_rules",
        "target": "pcp/roles/l3.md",
        "tier": 1,
        "rationale": "add concise verification rule",
        "patch_file": None,
        "immutable_check": "allowed",
    }


def test_cli_propose_allowed_dry_run_skips_event_emission(tmp_path: Path) -> None:
    repo_root = tmp_path / "propose_dry_repo"
    repo_root.mkdir()
    ops_dir = tmp_path / "propose_dry_ops"

    proc = _run_rsi_cli(
        "propose",
        "--surface",
        "pcp_rules",
        "--target",
        "pcp/roles/l3.md",
        "--tier",
        "1",
        "--rationale",
        "dry run check",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        "--dry-run",
        "--json",
        cwd=repo_root,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["audit_event_emitted"] is False
    assert data["dry_run"] is True
    assert not default_events_path(ops_dir).exists()


def test_cli_propose_without_ops_dir_skips_event_emission(tmp_path: Path) -> None:
    repo_root = tmp_path / "propose_no_ops_repo"
    repo_root.mkdir()

    proc = _run_rsi_cli(
        "propose",
        "--surface",
        "pcp_rules",
        "--target",
        "pcp/roles/l3.md",
        "--tier",
        "1",
        "--rationale",
        "no ops dir check",
        "--repo-root",
        str(repo_root),
        "--json",
        cwd=repo_root,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["audit_event_emitted"] is False
    assert data["dry_run"] is False
    assert not default_events_path(repo_root / ".ops").exists()


def test_cli_propose_immutable_rejection_exits_3_and_logs_event(tmp_path: Path) -> None:
    repo_root = tmp_path / "propose_reject_repo"
    repo_root.mkdir()
    ops_dir = tmp_path / "propose_reject_ops"

    proc = _run_rsi_cli(
        "propose",
        "--surface",
        "pcp_rules",
        "--target",
        "fractalpus/rsi/immutable_rails.py",
        "--tier",
        "1",
        "--rationale",
        "should be blocked",
        "--ops-dir",
        str(ops_dir),
        "--repo-root",
        str(repo_root),
        "--json",
        cwd=repo_root,
    )
    assert proc.returncode == 3, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["error"] == "immutable_rail_violation"
    assert data["exit_code"] == 3

    events = read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")
    assert len(events) == 1
    assert events[0]["payload"]["exit_code"] == 3
    assert "immutable_rails.py" in events[0]["payload"]["target"]
    assert read_events(ops_dir, event_filter="rsi.mutation_proposed") == []


# ---------------------------------------------------------------------------
# 4. ProposalSynthesizer(..., ops_dir=...) (#1585)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pass_as_kwarg", [False, True])
def test_proposal_synthesizer_isolated_ops_dir(
    tmp_path: Path,
    pass_as_kwarg: bool,
) -> None:
    repo_root = tmp_path / "synth_repo"
    repo_root.mkdir()
    isolated_ops = tmp_path / "isolated_ops"

    if pass_as_kwarg:
        synth = synth_mod.ProposalSynthesizer(repo_root, ops_dir=isolated_ops, ttl_seconds=60.0)
    else:
        synth = synth_mod.ProposalSynthesizer(repo_root, isolated_ops, ttl_seconds=60.0)

    proposal_path = synth.synthesize(
        "wave_five_test",
        _make_anomaly(),
        recommendation="Keep diffs minimal.",
    )
    assert proposal_path.is_file()
    assert proposal_path.parent.resolve() == (isolated_ops / "rsi_proposals").resolve()
    assert not (repo_root / ".ops").exists()

    listed = synth.list_proposals()
    assert len(listed) == 1
    assert listed[0]["symbol"] == "wave_five_test"
    assert listed[0]["advisory_only"] is True
    assert listed[0]["auto_commit"] is False

    # Prune expired using future cutoff
    removed = synth.prune_expired(now=time.time() + 120.0)
    assert removed == 1
    assert synth.list_proposals(include_expired=True) == []
    assert not (repo_root / ".ops").exists()


def test_proposal_synthesizer_default_ops_dir_stays_under_repo_root(tmp_path: Path) -> None:
    repo_root = tmp_path / "default_synth_repo"
    repo_root.mkdir()

    synth = synth_mod.ProposalSynthesizer(repo_root)
    proposal_path = synth.synthesize(
        "default_ops_check",
        _make_anomaly(),
        recommendation="Stay under repo_root/.ops.",
    )
    assert proposal_path.is_file()
    assert proposal_path.parent.resolve() == (repo_root / ".ops" / "rsi_proposals").resolve()
    assert len(synth.list_proposals()) == 1


@pytest.mark.parametrize("target_kind", ["ops_dir", "proposals_dir"])
def test_proposal_synthesizer_rejects_symlink_or_junction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> None:
    repo_root = tmp_path / "sym_repo"
    repo_root.mkdir()
    isolated_ops = tmp_path / "sym_ops"
    proposals_dir = isolated_ops / "rsi_proposals"
    proposals_dir.mkdir(parents=True)

    flagged = isolated_ops if target_kind == "ops_dir" else proposals_dir
    synth = synth_mod.ProposalSynthesizer(repo_root, ops_dir=isolated_ops)

    monkeypatch.setattr(
        synth_mod,
        "_is_symlink_or_junction",
        lambda p: Path(p) == flagged,
    )

    with pytest.raises(ValueError, match="symlink/junction"):
        synth.synthesize("sym_guard_test", _make_anomaly(), recommendation="must fail")
    with pytest.raises(ValueError, match="symlink/junction"):
        synth.list_proposals()
    with pytest.raises(ValueError, match="symlink/junction"):
        synth.prune_expired()


# ---------------------------------------------------------------------------
# 5. _merge_contents_no_conflict & gepa_merge blank-line fix (#1585)
# ---------------------------------------------------------------------------


def test_merge_disjoint_guardrails_no_spurious_blank_line() -> None:
    content_a = "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n"
    content_b = "# Header\n\n## RSI Guardrails\n- [TAG_B] rule B\n"

    merged_text = _merge_contents_no_conflict(content_a, content_b)
    assert merged_text == (
        "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n- [TAG_B] rule B\n"
    )

    cand_a = _make_candidate("cand-a", content_a, mast_codes=("TAG_A",))
    cand_b = _make_candidate("cand-b", content_b, mast_codes=("TAG_B",))
    merged_cand = gepa_merge(cand_a, cand_b)

    assert merged_cand.content == merged_text
    assert "+- [TAG_B] rule B" in merged_cand.diff_text
    assert "+\n+- [TAG_B]" not in merged_cand.diff_text
    assert "" not in merged_cand.added_lines


def test_merge_preserves_blank_line_before_new_section() -> None:
    content_a = "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n"
    content_b = "# Header\n\n## New Section\n- item\n"

    merged_text = _merge_contents_no_conflict(content_a, content_b)
    assert merged_text == (
        "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n\n## New Section\n- item\n"
    )


def test_merge_ignores_leading_blanks_in_b_and_trailing_blanks_in_a() -> None:
    content_a = "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n\n\n"
    content_b = "\n\n# Header\n\n## RSI Guardrails\n- [TAG_B] rule B\n\n"

    merged_text = _merge_contents_no_conflict(content_a, content_b)
    assert merged_text == (
        "# Header\n\n## RSI Guardrails\n- [TAG_A] rule A\n- [TAG_B] rule B\n"
    )
