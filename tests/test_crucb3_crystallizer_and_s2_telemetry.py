"""Adversarial falsification tests for Issue #10067 (CRUCB-3).

Verifies:
1. Multi-draft crystallizer ticks (12 drafts: mix of valid, noisy, and
   Bucket-A-unsafe/broken) do not starve behind budget_exhausted and graduate
   valid shadow-verified drafts (newly_crystallized_count >= 1) while rejecting
   broken drafts (fail-closed, zero artifacts for rejected drafts).
2. Incremental reflex_draft_cursor resumes after a deadline cut so drafts later
   in alphabetical order are never starved.
3. Chunked WAL reads that hit max_bytes_per_tick still pass the read chunk to
   graduation instead of discarding new_entries.
4. _run_3gear_triage and _fleet_ci_inspect_and_classify emit honest non-plumbing
   capability ledger receipts with gear="S2" / detail["tier"]=="S2" when S2
   actually succeeds, and never emit S2 when S2 is unavailable, fails, or
   returns empty/non-ok output.
"""

from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    DEFAULT_CURSOR_RELPATH,
    DEFAULT_REFLEX_DRAFTS_RELPATH,
    _ingest_reflex_drafts,
    run_smartscript_crystallizer_tick,
)
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    verify_shadow_receipt_integrity,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_ci_inspect_and_classify,
    _run_3gear_triage,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _setup_repo(repo_root: Path, *, auto_activate: bool = True) -> Path:
    _write_json(
        repo_root / ".ops" / "fractalpus.json",
        {"smartscripts": {"auto_activate": auto_activate}},
    )
    drafts_dir = repo_root / DEFAULT_REFLEX_DRAFTS_RELPATH
    drafts_dir.mkdir(parents=True, exist_ok=True)
    return drafts_dir


def _valid_multistep_draft(portal_id: str) -> dict[str, Any]:
    return {
        "portal_id": portal_id,
        "workflow_name": portal_id,
        "recurrence_count": 3,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": "run_ruff_check",
                "params": {"argv": ["ruff", "check", "src"]},
            },
            {
                "step_index": 1,
                "step_kind": "shell",
                "modality": "cli",
                "action": "run_pytest_targeted",
                "params": {"argv": ["pytest", "-q", "-n", "0", "tests/test_smoke.py"]},
            },
        ],
    }


def _noisy_draft(portal_id: str, cmd: str) -> dict[str, Any]:
    return {
        "portal_id": portal_id,
        "workflow_name": portal_id,
        "recurrence_count": 4,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": cmd,
                "params": {"command": cmd},
            }
        ],
    }


def _unsafe_draft(portal_id: str) -> dict[str, Any]:
    return {
        "portal_id": portal_id,
        "workflow_name": portal_id,
        "recurrence_count": 5,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": "rm -rf /",
                "params": {"argv": ["rm", "-rf", "/"]},
            },
            {
                "step_index": 1,
                "step_kind": "shell",
                "modality": "cli",
                "action": "echo done",
                "params": {"argv": ["echo", "done"]},
            },
        ],
    }


def _read_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def test_twelve_drafts_graduate_valid_and_reject_broken_fail_closed(tmp_path: Path) -> None:
    """12 mixed drafts: valid ones graduate with verified ledger receipts; broken ones fail closed."""
    repo = tmp_path / "repo_12_drafts"
    drafts_dir = _setup_repo(repo, auto_activate=True)

    # 8 noisy single-step drafts
    noisy_cmds = [
        'python -B -c "print(1)"',
        "gh run view 12345 --log-failed 2>&1",
        "gh issue view 9999",
        "pytest -q 2>&1",
        "git status 2>&1",
        "rg hooks fractalpus",
        "gh run watch 42",
        "echo hi 2>&1",
    ]
    noisy_ids: list[str] = []
    for idx, cmd in enumerate(noisy_cmds):
        pid = f"a_noisy_{idx:02d}"
        noisy_ids.append(pid)
        _write_json(drafts_dir / f"{pid}.smartscript.json", _noisy_draft(pid, cmd))

    # 1 malformed JSON draft
    (drafts_dir / "b_corrupt_00.smartscript.json").write_text("{not valid json", encoding="utf-8")

    # 1 unsafe multi-step draft
    unsafe_id = "c_unsafe_00"
    _write_json(drafts_dir / f"{unsafe_id}.smartscript.json", _unsafe_draft(unsafe_id))

    # 2 valid multi-step drafts placed AFTER all broken/noisy drafts alphabetically
    valid_ids = ["z_valid_verify_01", "z_valid_verify_02"]
    for vid in valid_ids:
        _write_json(drafts_dir / f"{vid}.smartscript.json", _valid_multistep_draft(vid))

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 490.0,
            "shadow_replay": lambda normalized: normalized,
        },
    )

    assert tick["reflex_drafts_scanned"] == 12
    assert tick["status"] == "ok"
    assert tick["newly_crystallized_count"] == 2
    assert sorted(tick["newly_crystallized_names"]) == valid_ids
    assert sorted(tick["activated_packs"]) == valid_ids
    rejected_ids = {r["skill_id"] for r in tick["reflex_drafts_rejected"]}
    assert rejected_ids == {*noisy_ids, "b_corrupt_00.smartscript", unsafe_id}

    store_dir = repo / ".ops" / "smartscripts"
    for vid in valid_ids:
        skill_dir = store_dir / vid
        assert (skill_dir / "active.json").is_file()
        assert (skill_dir / "manifest.json").is_file()
        assert (skill_dir / "script.py").is_file()
        manifest = json.loads((skill_dir / "manifest.json").read_text(encoding="utf-8"))
        assert verify_shadow_receipt_integrity(manifest["shadow_receipt_path"]) is True

    # Zero artifacts written for noisy, corrupt, or unsafe drafts.
    for bad_id in [*noisy_ids, "b_corrupt_00", unsafe_id]:
        assert not (store_dir / bad_id).exists()

    ledger_rows = _read_ledger(repo / ".ops" / "capability_ledger.jsonl")
    graduated_events = [
        r for r in ledger_rows if r.get("newly_crystallized") is True and r.get("state") == "verified"
    ]
    assert {r["capability_id"] for r in graduated_events} == set(valid_ids)


def test_reflex_draft_cursor_resumes_without_starving_later_drafts(tmp_path: Path) -> None:
    """When a tick hits deadline midway, cursor advances and next tick graduates later drafts."""
    repo = tmp_path / "repo_cursor_resume"
    drafts_dir = _setup_repo(repo, auto_activate=True)

    for idx in range(2):
        pid = f"a_noisy_{idx:02d}"
        _write_json(
            drafts_dir / f"{pid}.smartscript.json",
            _noisy_draft(pid, 'python -B -c "print(1)"'),
        )
    late_valid_id = "z_valid_late"
    _write_json(
        drafts_dir / f"{late_valid_id}.smartscript.json",
        _valid_multistep_draft(late_valid_id),
    )

    store_dir = repo / ".ops" / "smartscripts"
    cursor_state: dict[str, Any] = {
        "version": 1,
        "files": {},
        "reflex_draft_cursor": {"last_draft_name": "a_noisy_01.smartscript.json"},
    }

    scanned, _rejected, graduated, _receipts, _gate_rej, names, hit, advanced = _ingest_reflex_drafts(
        repo,
        store_dir=store_dir,
        staged_dir=store_dir / "staged",
        shadow_receipts_dir=store_dir / "shadow_receipts",
        auto_activate=True,
        dry_run=False,
        deadline=time.monotonic() + 5.0,
        shadow_replay_fn=lambda normalized: normalized,
        expected_shadow_digest=None,
        cursor_state=cursor_state,
    )
    assert scanned == 3
    assert hit is False
    assert advanced is True
    assert names == [late_valid_id]
    assert len(graduated) == 1
    # Cursor clears once the full sorted list completes without hitting deadline.
    assert "reflex_draft_cursor" not in cursor_state
    _ = DEFAULT_CURSOR_RELPATH


def test_chunked_wal_byte_cap_still_invokes_graduation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When WAL exceeds max_bytes_per_tick, budget_hit stays True but the read chunk is NOT discarded."""
    repo = tmp_path / "repo_chunked_wal"
    _setup_repo(repo, auto_activate=True)
    wal_path = repo / ".ops" / "trajectory_wal.jsonl"
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"session_id": f"s-{i}", "command": f"echo line-{i:04d} " + ("x" * 120)})
        for i in range(40)
    ]
    wal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    observed_wal_calls: list[int] = []

    class _FakeReport:
        def __init__(self) -> None:
            self.receipts: list[Any] = []

    def _fake_mine_and_graduate(tmp_wal: str, **_kwargs: Any) -> _FakeReport:
        text = Path(tmp_wal).read_text(encoding="utf-8")
        observed_wal_calls.append(len([ln for ln in text.splitlines() if ln.strip()]))
        return _FakeReport()

    import fractalpus.autopilot.subsystems.smartscript_crystallizer as mod

    monkeypatch.setattr(mod, "mine_and_graduate", _fake_mine_and_graduate)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={"max_bytes_per_tick": 1024, "time_budget_ms": 450.0},
    )
    assert tick["budget_hit"] is True
    assert tick["new_bytes_read"] > 0
    assert observed_wal_calls, "mine_and_graduate must still run on the read WAL chunk!"
    assert observed_wal_calls[0] > 0


def _install_fake_s2_provider(
    monkeypatch: pytest.MonkeyPatch,
    *,
    available: bool = True,
    status: str = "ok",
    raw_text: str = "Deterministic test assertion failure in test_foo.py; fix assertion.",
    model: str = "deepseek/deepseek-chat",
    cost_usd: float = 0.0004,
    raise_exc: Exception | None = None,
) -> dict[str, int]:
    calls = {"invoke": 0}

    class _FakeResp:
        def __init__(self) -> None:
            self.status = status
            self.raw_text = raw_text
            self.model = model
            self.cost_usd = cost_usd

    class _FakeOpenRouterFloorProvider:
        def is_available(self, cwd: Path | None = None) -> bool:
            _ = cwd
            return available

        def invoke(self, req: Any) -> _FakeResp:
            _ = req
            calls["invoke"] += 1
            if raise_exc is not None:
                raise raise_exc
            return _FakeResp()

    fake_mod = types.ModuleType("fractalpus.smartscripts.s2_providers.openrouter_floor")
    fake_mod.OpenRouterFloorProvider = _FakeOpenRouterFloorProvider  # type: ignore[attr-defined]
    monkeypatch.setitem(
        sys.modules,
        "fractalpus.smartscripts.s2_providers.openrouter_floor",
        fake_mod,
    )
    return calls


def test_s2_triage_emits_honest_non_plumbing_s2_ledger_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When real S2 succeeds, _run_3gear_triage emits a non-plumbing gear='S2' ledger event."""
    repo = tmp_path / "repo_s2_ok"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or" + "-placeholder-" + "unit")
    monkeypatch.setenv("JEV_API_KEY", "jev" + "-placeholder-" + "unit")

    calls = _install_fake_s2_provider(monkeypatch, status="ok")

    res = _run_3gear_triage(
        task="ci-unblock root-cause triage",
        context_text="AssertionError: expected 1 == 2",
        fallback_summary="deterministic failure",
        cwd=repo,
        prefer_s2=True,
        capability_id="ci-unblock",
    )

    assert calls["invoke"] == 1
    assert res["tier"] == "S2"
    assert res["triage_source"] == "openrouter_deepseek_s2"
    assert res["ledger_recorded"] is True

    rows = _read_ledger(repo / ".ops" / "capability_ledger.jsonl")
    assert len(rows) == 1
    ev = rows[0]
    assert ev["capability_id"] == "ci-unblock"
    assert ev["gear"] == "S2"
    assert ev["state"] == "effective"
    assert ev["detail"]["tier"] == "S2"
    assert ev["detail"]["workflow_class"] == "end_user"


def test_s2_failure_or_empty_response_never_emits_s2_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When S2 raises or returns empty/non-ok, ledger must record S0/S1 — never S2."""
    repo = tmp_path / "repo_s2_fail"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or" + "-placeholder-" + "unit")
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    _install_fake_s2_provider(monkeypatch, raise_exc=RuntimeError("provider 503"))
    res_err = _run_3gear_triage(
        task="ci-unblock root-cause triage",
        context_text="AssertionError: boom",
        fallback_summary="deterministic failure",
        cwd=repo,
        prefer_s2=True,
        capability_id="ci-unblock",
    )
    assert res_err["tier"] == "S0"
    assert "s2_error" in res_err.get("fallback_note", "")

    _install_fake_s2_provider(monkeypatch, status="error", raw_text="")
    res_empty = _run_3gear_triage(
        task="ci-unblock root-cause triage",
        context_text="AssertionError: boom",
        fallback_summary="deterministic failure",
        cwd=repo,
        prefer_s2=True,
        capability_id="ci-unblock",
    )
    assert res_empty["tier"] == "S0"

    rows = _read_ledger(repo / ".ops" / "capability_ledger.jsonl")
    assert len(rows) == 2
    assert all(r["gear"] == "S0" for r in rows)
    assert all(r["detail"]["tier"] == "S0" for r in rows)


def test_ci_unblock_deterministic_escalates_to_s2_and_records_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic ci-unblock log analysis escalates to S2 and records gear='S2' receipt."""
    repo = tmp_path / "repo_ci_unblock"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    log_file = repo / "failed_ci.log"
    log_file.write_text("AssertionError: expected ok got fail\nFAILED tests/test_x.py\n", encoding="utf-8")

    monkeypatch.setenv("OPENROUTER_API_KEY", "or" + "-placeholder-" + "unit")
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    calls = _install_fake_s2_provider(
        monkeypatch,
        raw_text="Assertion failed in tests/test_x.py; update expected value.",
    )

    out = _fleet_ci_inspect_and_classify(
        repo_root=str(repo),
        log_path=str(log_file),
        dry_run=False,
    )
    assert out["ok"] is True
    assert out["classification"] == "deterministic"
    assert out["tier"] == "S2"
    assert calls["invoke"] == 1

    rows = _read_ledger(repo / ".ops" / "capability_ledger.jsonl")
    assert len(rows) == 1
    assert rows[0]["capability_id"] == "ci-unblock"
    assert rows[0]["gear"] == "S2"
    assert rows[0]["detail"]["workflow_class"] == "end_user"
