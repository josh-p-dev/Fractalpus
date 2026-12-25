"""Tests for Live Jev Miner (#1591) and SmartScripts capability index refresh (#1583).

Covers:
1. Request schema emitted by ``miner._label_motif_detailed`` and real
   ``jev_adapter.validate_request_payload`` wire validation (UTF-8, no BOM).
2. All ``JevDecision`` response-parsing branches (choice, answer, probabilities
   argmax, list-shaped answers, unavailable/invalid/stale, empty/None answer).
3. ``mine_traces(..., use_jev=True, no_jev=False)`` end-to-end telemetry.
4. Legacy ``dict`` / ``str`` mock backward compatibility.
5. ``refresh_capability_index(store_dir)``, unhealthy skill exclusion,
   auto-refresh on ``SmartScriptCompiler.compile`` and ``mint_patched_version``,
   and end-to-end ``consult_context`` discovery.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.consult import consult_context
from fractalpus.smartscripts import miner as miner_mod
from fractalpus.smartscripts.compiler import (
    SmartScriptCompiler,
    SmartScriptManifest,
    SmartScriptStep,
    _write_version_artifacts,
    generate_script_source,
    mint_patched_version,
    refresh_capability_index,
)
from fractalpus.smartscripts.recorder import PROVENANCE_LIVE, TrajectoryRecorder

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import jev_adapter

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_REQUIRED_INDEX_FIELDS = frozenset(
    {
        "skill_id",
        "id",
        "name",
        "workflow_name",
        "description",
        "active_version",
        "provenance",
        "step_count",
        "health_state",
        "health",
        "command",
        "tags",
    }
)


def _make_decision(
    *,
    status: str = "ok",
    answer: dict[str, Any] | None = None,
    requested_model: str = jev_adapter.DEFAULT_MODEL,
    answered_model: str | None = jev_adapter.DEFAULT_MODEL,
    latency_ms: int = 42,
    fallback_reason: str | None = None,
    call_id: str | None = "call-w5-test",
    receipt_emitted: bool = True,
    error_code: str | None = None,
) -> jev_adapter.JevDecision:
    return jev_adapter.JevDecision(
        status=status,  # type: ignore[arg-type]
        answer=answer,
        requested_model=requested_model,
        answered_model=answered_model,
        state_digest="0" * 64,
        latency_ms=latency_ms,
        attempts=1,
        input_tokens=12,
        fallback_reason=fallback_reason,
        call_id=call_id,
        receipt_emitted=receipt_emitted,
        error_code=error_code,
    )


def _write_minimal_skill(
    store_dir: Path,
    skill_id: str,
    *,
    workflow_name: str | None = None,
    version: int = 1,
    provenance: str = PROVENANCE_LIVE,
    enabled: bool = True,
    rollback_disabled: bool = False,
    degraded: bool = False,
    health_json: dict[str, Any] | None = None,
    active_extra: dict[str, Any] | None = None,
) -> SmartScriptManifest:
    steps = [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="shell",
            action="python",
            params={"argv": [sys.executable, "-c", "print('step0')"]},
        ),
        SmartScriptStep(
            step_index=1,
            step_kind="shell",
            modality="shell",
            action="git",
            params={"argv": ["git", "status"]},
        ),
    ]
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name or skill_id.replace("-", "_"),
        version=version,
        provenance=provenance,
        steps=steps,
        enabled=enabled,
        rollback_disabled=rollback_disabled,
        degraded=degraded,
        compiled_at_utc="2026-12-25T00:00:00Z",
        script_filename=f"v{version}_script.py",
    )
    script_src = generate_script_source(manifest, store_dir=store_dir)
    _write_version_artifacts(store_dir, manifest, script_src, active_reason="test")
    skill_dir = store_dir / skill_id
    if health_json is not None:
        (skill_dir / "health.json").write_text(
            json.dumps(health_json, indent=2) + "\n", encoding="utf-8"
        )
    if active_extra:
        active_path = skill_dir / "active.json"
        active_data = json.loads(active_path.read_text(encoding="utf-8"))
        active_data.update(active_extra)
        active_path.write_text(
            json.dumps(active_data, indent=2) + "\n", encoding="utf-8"
        )
    return manifest


def _record_live_trajectories(
    wal_path: Path,
    workflow_name: str,
    *,
    runs: int = 2,
    cwd: Path | None = None,
) -> list[Any]:
    commands = [
        [sys.executable, "-c", "import sys; print('alpha'); sys.exit(0)"],
        [sys.executable, "-c", "import sys; print('beta'); sys.exit(0)"],
    ]
    trajs: list[Any] = []
    for _ in range(runs):
        rec = TrajectoryRecorder(
            workflow_name=workflow_name,
            wal_path=wal_path,
            inputs={},
            provenance=PROVENANCE_LIVE,
        )
        for cmd in commands:
            step = rec.run_shell(cmd, cwd=cwd, timeout_s=15.0, expected_exit_code=0)
            assert step.succeeded, f"step failed: {cmd} stderr={step.stderr}"
        trajs.append(rec.finish(verified=True))
    return trajs


# ---------------------------------------------------------------------------
# 1. Request Schema & validate_request_payload Proof
# ---------------------------------------------------------------------------


def test_jev_request_schema_and_validate_request_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _spy(*args: Any, **kwargs: Any) -> jev_adapter.JevDecision:
        calls.append((args, kwargs))
        return _make_decision(
            status="ok",
            answer={
                "model": jev_adapter.DEFAULT_MODEL,
                "answers": {"motif_label": {"choice": "git-workspace-inspect"}},
            },
        )

    monkeypatch.setattr(miner_mod, "_jev_ask_pack", _spy)

    label, source, reason, meta = miner_mod._label_motif_detailed(
        "motif-abc",
        ["git status", "git diff"],
        use_jev=True,
        no_jev=False,
    )
    assert label == "git-workspace-inspect"
    assert source == "jev"
    assert reason == ""
    assert meta["answered_model"] == jev_adapter.DEFAULT_MODEL

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert len(args) == 2
    assert kwargs == {"caller_scope": "smartscripts.motif_label", "timeout_s": 10.0}

    state, questions = args
    assert isinstance(state, dict)
    assert state["motif_id"] == "motif-abc"
    assert state["step_count"] == 2
    assert state["step_signatures"] == ["git status", "git diff"]
    assert isinstance(state["deterministic_label"], str)
    assert state["deterministic_label"]

    assert isinstance(questions, list)
    assert len(questions) == 1
    q = questions[0]
    assert q["id"] == "motif_label"
    assert q["type"] == "choice"
    criteria = q["criteria"]
    assert isinstance(criteria, dict)
    assert 3 <= len(criteria) <= 5
    for key in criteria:
        assert isinstance(key, str)
        assert _SLUG_RE.fullmatch(key), f"invalid criteria slug: {key!r}"

    # Build real wire payload and verify validate_request_payload returns BOM-free UTF-8
    qmap = jev_adapter._normalize_questions_map(questions)
    payload = jev_adapter._build_systemone_payload(
        jev_adapter.DEFAULT_MODEL, state, qmap
    )
    wire_bytes = jev_adapter.validate_request_payload(payload)
    assert isinstance(wire_bytes, bytes)
    assert not wire_bytes.startswith(b"\xef\xbb\xbf")
    decoded = json.loads(wire_bytes.decode("utf-8"))
    assert decoded["model"] == jev_adapter.DEFAULT_MODEL
    assert decoded["state"]["motif_id"] == "motif-abc"
    assert decoded["questions"]["motif_label"]["type"] == "choice"


# ---------------------------------------------------------------------------
# 2. JevDecision Response Parsing (All Branches)
# ---------------------------------------------------------------------------


def test_jev_decision_choice_branch_and_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = _make_decision(
        status="ok",
        answer={
            "model": "jev-1.16.0",
            "answers": {"motif_label": {"choice": "git-workspace-inspect"}},
        },
        answered_model="jev-1.16.0",
        call_id="call-choice-1",
        receipt_emitted=True,
        latency_ms=37,
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, meta = miner_mod._label_motif_detailed(
        "motif-choice", ["git status", "git diff"], use_jev=True, no_jev=False
    )
    assert (label, source, reason) == ("git-workspace-inspect", "jev", "")
    assert meta["answered_model"] == "jev-1.16.0"
    assert meta["call_id"] == "call-choice-1"
    assert meta["receipt_emitted"] is True
    assert meta["latency_ms"] == 37


def test_jev_decision_answer_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    decision = _make_decision(
        status="ok",
        answer={"answers": {"motif_label": {"answer": "run-test-suite"}}},
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, _meta = miner_mod._label_motif_detailed(
        "motif-answer", ["pytest tests/a.py", "pytest tests/b.py"], use_jev=True, no_jev=False
    )
    assert label == "run-test-suite"
    assert source == "jev"
    assert reason == ""


def test_jev_decision_probabilities_argmax(monkeypatch: pytest.MonkeyPatch) -> None:
    decision = _make_decision(
        status="ok",
        answer={
            "answers": {
                "motif_label": {
                    "probabilities": {
                        "code-quality-check": 0.88,
                        "shell-ops-workflow": 0.12,
                    }
                }
            }
        },
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, _meta = miner_mod._label_motif_detailed(
        "motif-probs", ["ruff check", "mypy src"], use_jev=True, no_jev=False
    )
    assert label == "code-quality-check"
    assert source == "jev"
    assert reason == ""


def test_jev_decision_list_shaped_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    decision = _make_decision(
        status="ok",
        answer={
            "answers": [
                {"id": "other_q", "choice": "shell-ops-workflow"},
                {"id": "motif_label", "choice": "python-script-workflow"},
            ]
        },
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, _meta = miner_mod._label_motif_detailed(
        "motif-list", ["python a.py", "python b.py"], use_jev=True, no_jev=False
    )
    assert label == "python-script-workflow"
    assert source == "jev"
    assert reason == ""


@pytest.mark.parametrize(
    ("status", "fallback_reason", "error_code", "expected_detail"),
    [
        ("unavailable", "network_error", None, "network_error"),
        ("invalid", None, "http_422", "http_422"),
        ("stale", "cache_stale", None, "cache_stale"),
    ],
)
def test_jev_decision_non_ok_statuses_fallback(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    fallback_reason: str | None,
    error_code: str | None,
    expected_detail: str,
) -> None:
    decision = _make_decision(
        status=status,
        answer=None,
        fallback_reason=fallback_reason,
        error_code=error_code,
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, meta = miner_mod._label_motif_detailed(
        "motif-nonok", ["git status", "git diff"], use_jev=True, no_jev=False
    )
    assert label == "git-status-git-diff"
    assert source == "deterministic_fallback"
    assert f"jev_{status}" in reason
    assert expected_detail in reason
    assert meta["status"] == status


@pytest.mark.parametrize(
    ("answer", "expected_reason_fragment"),
    [
        ({"answers": {"motif_label": {"choice": ""}}}, "jev_invalid_label"),
        (None, "jev_ok: no_answer"),
    ],
)
def test_jev_decision_empty_or_none_answer_fallback(
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, Any] | None,
    expected_reason_fragment: str,
) -> None:
    decision = _make_decision(status="ok", answer=answer, fallback_reason=None, error_code=None)
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    label, source, reason, _meta = miner_mod._label_motif_detailed(
        "motif-empty", ["git status", "git diff"], use_jev=True, no_jev=False
    )
    assert label == "git-status-git-diff"
    assert source == "deterministic_fallback"
    assert expected_reason_fragment in reason


# ---------------------------------------------------------------------------
# 3. mine_traces(..., use_jev=True, no_jev=False) End-to-End Telemetry
# ---------------------------------------------------------------------------


def test_mine_traces_end_to_end_jev_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traces_path = tmp_path / "cognitive_traces.jsonl"
    store_dir = tmp_path / "smartscripts_store"

    events = [
        {
            "schema_version": "2.0",
            "session_id": "sess-1",
            "tool_name": "git_status",
            "command_skeleton": "git status",
            "exit_code": 0,
        },
        {
            "schema_version": "2.0",
            "session_id": "sess-1",
            "tool_name": "git_diff",
            "command_skeleton": "git diff",
            "exit_code": 0,
        },
        {
            "schema_version": "2.0",
            "session_id": "sess-2",
            "tool_name": "git_status",
            "command_skeleton": "git status",
            "exit_code": 0,
        },
        {
            "schema_version": "2.0",
            "session_id": "sess-2",
            "tool_name": "git_diff",
            "command_skeleton": "git diff",
            "exit_code": 0,
        },
    ]
    traces_path.write_text(
        "".join(json.dumps(ev) + "\n" for ev in events),
        encoding="utf-8",
    )

    decision = _make_decision(
        status="ok",
        answer={
            "model": "jev-1.16.0",
            "answers": {"motif_label": {"choice": "git-workspace-inspect"}},
        },
        answered_model="jev-1.16.0",
        call_id="call-w5-test",
        receipt_emitted=True,
        latency_ms=42,
    )
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: decision)

    result = miner_mod.mine_traces(
        traces_path,
        store_dir=store_dir,
        min_support=2,
        use_jev=True,
        no_jev=False,
    )
    assert result["admitted_count"] >= 1
    motif = next(m for m in result["admitted"] if m["signatures"] == ["git status", "git diff"])
    assert motif["label"] == "git-workspace-inspect"
    assert motif["label_source"] == "jev"
    assert motif["jev_fallback_reason"] == ""
    assert motif["jev_model"] == "jev-1.16.0"
    assert motif["jev_call_id"] == "call-w5-test"
    assert motif["jev_receipt_emitted"] is True
    assert motif["jev_latency_ms"] == 42

    saved_store = json.loads((store_dir / miner_mod.MOTIFS_FILENAME).read_text(encoding="utf-8"))
    saved_motif = saved_store["motifs"][motif["motif_id"]]
    assert saved_motif["label_source"] == "jev"
    assert saved_motif["jev_model"] == "jev-1.16.0"
    assert saved_motif["jev_call_id"] == "call-w5-test"
    assert saved_motif["jev_receipt_emitted"] is True
    assert saved_motif["jev_latency_ms"] == 42


# ---------------------------------------------------------------------------
# 4. Legacy dict / str Mock Backward Compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mock_resp", "expected_label"),
    [
        ({"label": "custom-git-flow"}, "custom-git-flow"),
        ({"answers": {"motif_label": {"choice": "git-workspace-inspect"}}}, "git-workspace-inspect"),
        ("build-and-verify", "build-and-verify"),
    ],
)
def test_legacy_dict_and_str_mock_compatibility(
    monkeypatch: pytest.MonkeyPatch,
    mock_resp: Any,
    expected_label: str,
) -> None:
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: mock_resp)
    label, source, reason = miner_mod._label_motif_with_reason(
        "motif-legacy", ["git status", "git diff"], use_jev=True, no_jev=False
    )
    assert (label, source, reason) == (expected_label, "jev", "")


# ---------------------------------------------------------------------------
# 5. refresh_capability_index(store_dir) & Auto-Refresh (#1583)
# ---------------------------------------------------------------------------


def test_refresh_capability_index_fields_and_exclusions(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"

    # Healthy skill (included)
    _write_minimal_skill(store_dir, "alpha-healthy-flow", workflow_name="alpha_healthy_flow")

    # Unhealthy / excluded skills across all exclusion paths
    _write_minimal_skill(
        store_dir, "excl-health-degraded", health_json={"health_state": "degraded"}
    )
    _write_minimal_skill(
        store_dir, "excl-health-quarantined", health_json={"health_state": "quarantined"}
    )
    _write_minimal_skill(
        store_dir, "excl-health-retired", health_json={"health_state": "retired"}
    )
    _write_minimal_skill(
        store_dir, "excl-health-disabled", health_json={"health_state": "disabled"}
    )
    _write_minimal_skill(
        store_dir, "excl-active-degraded", active_extra={"health_state": "degraded"}
    )
    _write_minimal_skill(
        store_dir, "excl-active-quarantined", active_extra={"quarantined": True}
    )
    _write_minimal_skill(store_dir, "excl-manifest-disabled", enabled=False)
    _write_minimal_skill(store_dir, "excl-manifest-rollback", rollback_disabled=True)
    _write_minimal_skill(store_dir, "excl-manifest-degraded", degraded=True)

    index_path = refresh_capability_index(store_dir)
    assert index_path == store_dir / "capability_index.json"
    assert index_path.is_file()

    # No lingering atomic temp files
    assert list(store_dir.glob("*.tmp")) == []

    data = json.loads(index_path.read_text(encoding="utf-8"))
    assert "skills" in data and "scripts" in data
    assert isinstance(data["skills"], list)
    assert isinstance(data["scripts"], list)
    assert data["skills"] == data["scripts"]

    skill_ids = [entry["skill_id"] for entry in data["skills"]]
    assert skill_ids == ["alpha-healthy-flow"]

    entry = data["skills"][0]
    assert _REQUIRED_INDEX_FIELDS.issubset(entry.keys())
    assert entry["skill_id"] == "alpha-healthy-flow"
    assert entry["id"] == "alpha-healthy-flow"
    assert entry["name"] == "alpha-healthy-flow"
    assert entry["workflow_name"] == "alpha_healthy_flow"
    assert entry["active_version"] == 1
    assert entry["provenance"] == PROVENANCE_LIVE
    assert entry["step_count"] == 2
    assert entry["health_state"] == "healthy"
    assert entry["health"] == "healthy"
    assert entry["command"] == "fractalpus smartscripts run alpha-healthy-flow"
    assert isinstance(entry["tags"], list) and "smartscript" in entry["tags"]
    assert isinstance(entry["description"], str) and entry["description"]


def test_compile_and_mint_patched_version_auto_refresh_and_consult_context(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    store_dir = ops_dir / "smartscripts"
    wal_path = tmp_path / "trajectories.wal.jsonl"

    workflow_name = "widget_pipeline_sync"
    trajs = _record_live_trajectories(wal_path, workflow_name, runs=2, cwd=tmp_path)

    compiler = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=True)
    manifest_v1, _script_v1 = compiler.compile(
        workflow_name, trajs, out_dir=store_dir
    )

    index_path = store_dir / "capability_index.json"
    assert index_path.is_file(), "compile() must auto-refresh capability_index.json"
    idx_v1 = json.loads(index_path.read_text(encoding="utf-8"))
    v1_entries = {e["skill_id"]: e for e in idx_v1["scripts"]}
    assert manifest_v1.skill_id in v1_entries
    assert v1_entries[manifest_v1.skill_id]["active_version"] == 1

    # mint_patched_version must auto-refresh capability_index.json with active_version == 2
    patched_steps = list(manifest_v1.steps)
    patched_steps[0] = SmartScriptStep(
        step_index=0,
        step_kind=patched_steps[0].step_kind,
        modality=patched_steps[0].modality,
        action=patched_steps[0].action,
        params={"argv": [sys.executable, "-c", "import sys; print('alpha-v2'); sys.exit(0)"]},
        expected_exit_code=0,
    )
    manifest_v2, _sp2, _mp2 = mint_patched_version(
        manifest_v1,
        patched_steps,
        out_dir=store_dir,
        heal_reason="w5_refresh_check",
        heal_patch={"step_index": 0, "change": "alpha-v2"},
    )
    assert manifest_v2.version == 2

    idx_v2 = json.loads(index_path.read_text(encoding="utf-8"))
    v2_entries = {e["skill_id"]: e for e in idx_v2["scripts"]}
    assert v2_entries[manifest_v1.skill_id]["active_version"] == 2
    assert idx_v2["skills"] == idx_v2["scripts"]

    # End-to-end integration with consult_context
    result = consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        brief_text="Run the widget_pipeline_sync automation workflow",
        use_cache=False,
    )
    assert manifest_v1.skill_id in result["sections"]["smartscripts"]
    assert manifest_v1.skill_id in result["prompt_block"]
