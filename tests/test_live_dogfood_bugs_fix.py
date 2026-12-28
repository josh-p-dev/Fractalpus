"""Behavioral regression tests for the 3 live Windows dogfood bug fixes.

Covers:
1. CLI fast-path dispatch (`doctor`, `capabilities`, `doctrine`), non-blocking
   daemon threads in doctor healer, O(1) wheel distribution lookup, in-process
   current-Python version probe, and O(1) fast default organ check.
2. Bounded `os.scandir` Antigravity harvesting (`since_mtime`, `newest_first`,
   `max_scan_seconds`, zero prompt truncation) and fast non-network
   `doctrine capture --dry-run` preview.
3. Hosted `jev-1.16.0` `ask_s1_pack` wire-question alias normalization
   (`question`/`prompt`/`instruction`/`query` -> `instructions`, `options` ->
   `criteria`), nested response confidence extraction, tri-state gating,
   compatibility properties (`cost_usd`, `probability`), and error propagation.
"""

from __future__ import annotations

import importlib.metadata as _ilm
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.commands.cli_cells import doctor_caps_cell
from fractalpus.doctrine import capture as doctrine_capture
from fractalpus.doctor_cells import healer as doctor_healer
from fractalpus.doctor_cells import mcp_smartscripts
from fractalpus.doctor_cells import native_blood
from fractalpus.intent_archaeology.harvesters import antigravity as ag_harvester
from fractalpus.smartscripts import jev_s1_adapter

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Bug 1: doctor & capabilities warp speed, daemon threads, O(1) probes
# ---------------------------------------------------------------------------


def test_cli_fast_path_help_for_doctor_capabilities_and_doctrine() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKTREE_ROOT)
    for subcmd in ("doctor", "capabilities", "doctrine"):
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus", subcmd, "--help"],
            cwd=str(WORKTREE_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 0, f"{subcmd} --help failed: {proc.stderr}"
        assert subcmd in (proc.stdout + proc.stderr).lower()


def test_doctor_healer_uses_daemon_threads_without_atexit_hang(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()

    def _fast_check(_root: Path, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "fast.ok",
            "severity": "INFO",
            "status": "ok",
            "fixable": False,
            "fixed": False,
            "symptom": "fast ok",
            "root_cause": "",
            "evidence": {},
            "remediation": "",
        }

    def _slow_check(_root: Path, _ctx: dict[str, Any]) -> dict[str, Any]:
        started.set()
        time.sleep(2.0)
        return _fast_check(_root, _ctx)

    registry = {"fast.ok": _fast_check, "slow.hang": _slow_check}
    monkeypatch.setenv("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", "0.15")
    monkeypatch.setattr(
        doctor_healer,
        "_resolve_attr",
        lambda name, default=None: (
            registry
            if name == "_CHECK_REGISTRY"
            else (("fast.ok", "slow.hang") if name == "CHECK_IDS" else default)
        ),
    )

    t0 = time.perf_counter()
    report = doctor_healer.run_doctor(tmp_path)
    elapsed = time.perf_counter() - t0

    assert started.is_set()
    assert elapsed < 1.2
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["fast.ok"]["status"] == "ok"
    assert by_id["slow.hang"]["status"] == "warn"
    assert by_id["slow.hang"]["evidence"].get("timed_out") is True
    # Must not leave any non-daemon threads alive
    leaked = [
        t for t in threading.enumerate()
        if not t.daemon and t is not threading.main_thread()
    ]
    assert leaked == []


def test_doctor_organ_runtime_activation_fast_default_mode(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    (tmp_path / ".ops" / "fractalpus.json").write_text("{}", encoding="utf-8")

    t0 = time.perf_counter()
    res = mcp_smartscripts._check_organ_runtime_activation(
        tmp_path,
        {"fast_default_run": True},
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.5
    assert res["status"] == "ok"
    assert res["evidence"].get("fast_mode") is True


def test_resolve_installed_wheel_version_uses_o1_distribution_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeDist:
        version = "9.9.9"
        _path = Path("/site-packages/fractalpus-9.9.9.dist-info")

    def _fail_scan() -> Any:
        raise AssertionError("Should not iterate all distributions when direct lookup succeeds")

    monkeypatch.setattr(_ilm, "distribution", lambda _name: _FakeDist())
    monkeypatch.setattr(_ilm, "distributions", _fail_scan)

    assert doctor_caps_cell._resolve_installed_wheel_version() == "9.9.9"


def test_native_blood_reads_current_interpreter_in_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus

    spawned: list[list[str]] = []
    real_run = subprocess.run

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        spawned.append(list(cmd))
        if cmd and cmd[0] in ("where.exe", "which"):
            return types.SimpleNamespace(returncode=0, stdout=f"{sys.executable}\n", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(native_blood.subprocess, "run", _fake_run)
    rows = native_blood._probe_python_fractalpus_versions()

    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert rows[0]["version"] == fractalpus.__version__
    # Only PATH discovery command was spawned; sys.executable was read in-process.
    assert all(c[0] in ("where.exe", "which") for c in spawned)


# ---------------------------------------------------------------------------
# Bug 2: Bounded scandir harvester & fast doctrine capture --dry-run
# ---------------------------------------------------------------------------


def _write_ag_session(
    brain_root: Path,
    session_id: str,
    repo_root: Path,
    prompt_text: str,
    *,
    mtime: float,
) -> Path:
    session_dir = brain_root / session_id
    logs_dir = session_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    lines = [
        json.dumps({"role": "system", "workspace_root": str(repo_root)}),
        json.dumps({"role": "user", "content": prompt_text, "timestamp": mtime}),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(transcript, (mtime, mtime))
    os.utime(logs_dir, (mtime, mtime))
    os.utime(session_dir, (mtime, mtime))
    return session_dir


def test_antigravity_harvester_since_mtime_newest_first_and_no_truncation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brain = tmp_path / "brain"
    brain.mkdir()

    now = time.time()
    old_t = now - 3600.0
    mid_t = now - 30.0
    new_t = now - 5.0

    long_prompt = "Architectural principle: " + ("verify real behavior end to end. " * 60) + "END_TAIL_MARKER"
    _write_ag_session(brain, "sess-old", repo, "Old prompt that should be skipped by since_mtime", mtime=old_t)
    _write_ag_session(brain, "sess-mid", repo, "Mid prompt within window", mtime=mid_t)
    _write_ag_session(brain, "sess-new", repo, long_prompt, mtime=new_t)

    # since_mtime filters out old_t while keeping mid_t and new_t
    res = ag_harvester.harvest_antigravity(
        repo,
        roots=[brain],
        since_mtime=now - 60.0,
        newest_first=True,
    )
    sids = [p.session_id for p in res.prompts]
    assert sids == ["sess-new", "sess-mid"]
    assert res.prompts[0].text.endswith("END_TAIL_MARKER")
    assert len(res.prompts[0].text) == len(long_prompt)

    # Zero time budget stops cleanly without failing or truncating
    bounded = ag_harvester.harvest_antigravity(
        repo,
        roots=[brain],
        max_scan_seconds=0.0,
        newest_first=True,
    )
    assert bounded.files_scanned == 0
    assert bounded.prompts == ()


def test_doctrine_capture_dry_run_preview_skips_remote_s1_s2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    monkeypatch.setattr(doctrine_capture, "_is_jev_available", lambda: True)
    monkeypatch.setattr(doctrine_capture, "_is_openrouter_available", lambda: True)

    def _forbid_network(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Remote S1/S2 must not be invoked during default dry_run")

    monkeypatch.setattr(doctrine_capture, "_run_default_s1_triage", _forbid_network)
    monkeypatch.setattr(doctrine_capture, "_run_default_s2_synthesis", _forbid_network)
    monkeypatch.setattr(
        doctrine_capture,
        "harvest_repo_prompts",
        lambda *_a, **_kw: [
            {
                "prompt_id": "dry-p1",
                "source_harness": "antigravity",
                "text": "Prefer bounded scans and honest dry-run previews.",
            }
        ],
    )

    receipt = doctrine_capture.run_doctrine_capture(tmp_path, dry_run=True)

    assert receipt["status"] == "dry_run_preview"
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["new_prompts_count"] == 1
    assert receipt["candidates"] == []
    assert receipt["coverage_receipt"]["truncated_bytes"] == 0
    assert not (tmp_path / doctrine_capture.CURSOR_REL_PATH).exists()
    assert not (tmp_path / doctrine_capture.CANDIDATES_REL_PATH).exists()


def test_doctrine_capture_dry_run_with_injected_clients_still_executes(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    calls = {"s1": 0, "s2": 0}

    def _s1(*_a: Any, **_kw: Any) -> dict[str, Any]:
        calls["s1"] += 1
        return {"ok": True, "has_new_doctrine": False}

    def _s2(*_a: Any, **_kw: Any) -> dict[str, Any]:
        calls["s2"] += 1
        return {"candidates": []}

    receipt = doctrine_capture.run_doctrine_capture(
        tmp_path,
        dry_run=True,
        harvester=lambda *_a, **_kw: [{"prompt_id": "inj-1", "text": "Injected client test prompt."}],
        s1_client=_s1,
        s2_client=_s2,
    )
    assert calls["s1"] == 1
    assert receipt["status"] == "no_new_doctrine"
    assert receipt["dry_run"] is True


# ---------------------------------------------------------------------------
# Bug 3: Hosted jev-1.16.0 ask_s1_pack alias normalization, confidence, error
# ---------------------------------------------------------------------------


def test_validate_wire_questions_promotes_aliases_and_choice_options() -> None:
    qs = [
        {"id": "q1", "type": "noul", "question": "Is this safe?"},
        {"id": "q2", "type": "noul", "prompt": "Should we proceed?"},
        {"id": "q3", "type": "score", "instruction": "Rate quality."},
        {"id": "q4", "type": "box", "query": "Locate submit button."},
        {"id": "q5", "type": "choice", "question": "Pick one", "options": ["alpha", "beta"]},
        {
            "id": "q6",
            "type": "choice",
            "instructions": "Canonical wins",
            "question": "Ignored alias",
            "options": {"a": "Option A", "b": "Option B"},
        },
    ]
    out = jev_s1_adapter.validate_wire_questions(qs)

    assert out[0] == {"id": "q1", "type": "noul", "instructions": "Is this safe?"}
    assert out[1] == {"id": "q2", "type": "noul", "instructions": "Should we proceed?"}
    assert out[2] == {"id": "q3", "type": "score", "instructions": "Rate quality."}
    assert out[3] == {"id": "q4", "type": "box", "instructions": "Locate submit button."}
    assert out[4] == {
        "id": "q5",
        "type": "choice",
        "instructions": "Pick one",
        "criteria": {"alpha": "alpha", "beta": "beta"},
    }
    assert out[5] == {
        "id": "q6",
        "type": "choice",
        "instructions": "Canonical wins",
        "criteria": {"a": "Option A", "b": "Option B"},
    }
    for item in out:
        for alias in ("question", "prompt", "instruction", "query", "options"):
            assert alias not in item


def test_ask_s1_pack_normalizes_wire_payload_and_extracts_hosted_noul_confidence() -> None:
    seen_questions: list[dict[str, Any]] = []

    def _fake_ask_pack(state: Any, questions: list[dict[str, Any]], **_kw: Any) -> Any:
        seen_questions.extend(questions)
        return types.SimpleNamespace(
            status="ok",
            answer={
                "model": HOSTED_JEV_MODEL_ID,
                "answers": {"probe_actionable": {"type": "noul", "noul": 0.89}},
                "usage": {"input_tokens": 250, "output_tokens": 20},
            },
            answered_model=HOSTED_JEV_MODEL_ID,
            input_tokens=250,
            output_tokens=20,
            latency_ms=142.0,
            call_id="01a2becd-0000-7000-8000-000000000001",
            error_code=None,
            http_error_summary=None,
            fallback_reason=None,
        )

    decision = jev_s1_adapter.ask_s1_pack(
        {"task": "V16 live crucible readiness probe"},
        [
            {
                "id": "probe_actionable",
                "type": "noul",
                "question": "Is a read-only repository health benchmark safe to run?",
            }
        ],
        model=HOSTED_JEV_MODEL_ID,
        ask_pack_fn=_fake_ask_pack,
    )

    assert len(seen_questions) == 1
    assert seen_questions[0]["instructions"] == "Is a read-only repository health benchmark safe to run?"
    assert "question" not in seen_questions[0]
    assert decision.status == "ok"
    assert decision.confidence == pytest.approx(0.89)
    assert decision.probability == pytest.approx(0.89)
    assert decision.tri_state == "act"
    assert decision.error is None
    assert decision.cost_usd == decision.estimated_cost_usd
    assert decision.call_id == "01a2becd-0000-7000-8000-000000000001"


def test_extract_confidence_choice_score_box_and_non_ok_error_propagation() -> None:
    # Choice mapping probabilities
    choice_dec = jev_s1_adapter.JevS1Decision(
        status="ok",
        answer={
            "model": HOSTED_JEV_MODEL_ID,
            "answers": {
                "route": {
                    "type": "choice",
                    "probabilities": {"fast": 0.12, "safe": 0.84},
                }
            },
        },
    )
    assert jev_s1_adapter._extract_confidence(choice_dec) == pytest.approx(0.84)
    assert jev_s1_adapter.decide_tri_state(choice_dec) == "act"

    # Box nested confidence
    box_dec = jev_s1_adapter.JevS1Decision(
        status="ok",
        answer={
            "answers": {
                "btn": {
                    "type": "box",
                    "box": {"top": 0.1, "left": 0.1, "bottom": 0.2, "right": 0.2, "confidence": 0.35},
                }
            }
        },
    )
    assert jev_s1_adapter._extract_confidence(box_dec) == pytest.approx(0.35)
    assert jev_s1_adapter.decide_tri_state(box_dec) == "hold"

    # Non-ok error propagation from JevDecision-like object
    def _fake_invalid(_state: Any, _questions: Any, **_kw: Any) -> Any:
        return types.SimpleNamespace(
            status="invalid",
            answer=None,
            answered_model=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=50.0,
            call_id="01a2becd-0000-7000-8000-000000000002",
            error_code="http_400",
            http_error_summary="HTTP 400 invalid question payload",
            fallback_reason="invalid_request",
        )

    bad = jev_s1_adapter.ask_s1_pack(
        {"task": "bad"},
        [{"id": "q1", "type": "noul", "instructions": "Check"}],
        ask_pack_fn=_fake_invalid,
    )
    assert bad.status == "invalid"
    assert bad.error == "HTTP 400 invalid question payload"
    assert bad.confidence is None
    assert bad.tri_state == "escalate"
