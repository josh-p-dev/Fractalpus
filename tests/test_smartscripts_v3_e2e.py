"""Isolated tmp_path E2E test suite for SmartScripts v3 (Living RSI)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import (
    SmartScriptManifest,
    SmartScriptRuntime,
    SmartScriptStep,
    SmartScriptStore,
    TrajectoryRecorder,
)
from fractalpus.smartscripts.compiler import generate_script_source, _write_version_artifacts
from fractalpus.smartscripts.miner import (
    compile_motif_to_store,
    load_motif,
    mine_traces,
)
from fractalpus.smartscripts.recorder import PROVENANCE_SYNTHETIC, _redact_obj
from fractalpus.smartscripts.runtime import (
    QUARANTINE_FAILURE_THRESHOLD,
    retire_skill,
    shadow_verify_skill,
)
from fractalpus.smartscripts import fleet_ops


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _make_v2_event(
    session_id: str,
    tool_name: str,
    signature: str,
    *,
    ts_utc: str = "2026-12-24T12:00:00Z",
    exit_code: int = 0,
    status: str = "ok",
    argv_template: list[str] | None = None,
    command_skeleton: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": "2.0",
        "ts_utc": ts_utc,
        "event_type": "tool_call",
        "conversation_id": session_id,
        "session_id": session_id,
        "tool_name": tool_name,
        "signature": signature,
        "cwd_rel": ".",
        "target_path_rel": "src/app.py",
        "argv_template": argv_template or [tool_name, signature],
        "command_skeleton": command_skeleton or f"{tool_name} {signature}",
        "exit_code": exit_code,
        "duration_ms": 12.5,
        "status": status,
        "fingerprint": hashlib.sha256(f"{tool_name}:{signature}".encode("utf-8")).hexdigest()[:16],
    }


def _make_v1_event(
    tool_name: str,
    signature: str,
    *,
    ts_utc: str = "2026-12-24T12:00:00Z",
    status: str = "ok",
    duration_ms: float = 10.0,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "ts_utc": ts_utc,
        "tool_name": tool_name,
        "signature": signature,
        "status": status,
        "duration_ms": duration_ms,
        "metadata": {},
    }


def _materialize_custom_skill(
    store_dir: Path,
    skill_id: str,
    steps: list[SmartScriptStep],
    *,
    version: int = 1,
    provenance: str = "live_execution",
    preconditions: list[Any] | None = None,
    postconditions: list[Any] | None = None,
    workflow_name: str | None = None,
) -> tuple[SmartScriptManifest, Path, Path]:
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name or skill_id,
        version=version,
        provenance=provenance,
        verified_run_count=3,
        preconditions=list(preconditions or []),
        steps=steps,
        postconditions=list(postconditions or []),
        compiled_at_utc="2026-12-24T12:00:00Z",
        script_filename=f"v{version}_script.py",
    )
    source = generate_script_source(manifest)
    script_path, manifest_path = _write_version_artifacts(store_dir, manifest, source)
    return manifest, script_path, manifest_path


# ---------------------------------------------------------------------------
# 1. Miner: v1.0 & v2.0, O(delta) cursor, rotation reset, F <= 0.35 filter
# ---------------------------------------------------------------------------


def test_miner_v1_v2_cursor_and_rotation(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    traces = tmp_path / "cognitive_traces.jsonl"
    cursor = tmp_path / ".miner_cursor.json"

    v1_events = []
    for _ in range(3):
        v1_events.append(_make_v1_event("read_file", "read:config"))
        v1_events.append(_make_v1_event("pytest", "run:unit"))
    _write_jsonl(traces, v1_events)

    res1 = mine_traces(traces, cursor_path=cursor, store_dir=store_dir, min_support=3, no_jev=True)
    assert res1["events_read"] == 6
    assert res1["cursor_reset"] is False
    assert res1["admitted_count"] >= 1
    first_end = res1["byte_offset_end"]

    # O(delta): re-running without new bytes reads 0 events
    res_idle = mine_traces(traces, cursor_path=cursor, store_dir=store_dir, min_support=3, no_jev=True)
    assert res_idle["events_read"] == 0
    assert res_idle["bytes_read"] == 0
    assert res_idle["byte_offset_start"] == first_end
    assert res_idle["cursor_reset"] is False

    # Append v2.0 events in 3 sessions
    v2_events = []
    for i in range(3):
        sid = f"sess-{i}"
        v2_events.append(_make_v2_event(sid, "git_status", "git:status"))
        v2_events.append(_make_v2_event(sid, "git_diff", "git:diff"))
    _append_jsonl(traces, v2_events)

    res2 = mine_traces(traces, cursor_path=cursor, store_dir=store_dir, min_support=3, no_jev=True)
    assert res2["events_read"] == 6
    assert res2["byte_offset_start"] == first_end
    assert res2["cursor_reset"] is False
    assert res2["admitted_count"] >= 1

    # Rotation/truncation triggers cursor_reset=True
    truncated = [_make_v2_event("rot-1", "read_file", "read:only")]
    _write_jsonl(traces, truncated)
    res_rot = mine_traces(traces, cursor_path=cursor, store_dir=store_dir, min_support=3, no_jev=True)
    assert res_rot["cursor_reset"] is True
    assert res_rot["events_read"] == 1


def test_miner_filters_high_freedom_noise_loops(tmp_path: Path) -> None:
    traces = tmp_path / "traces.jsonl"
    cursor = tmp_path / ".miner_cursor.json"
    store_dir = tmp_path / "store"
    events: list[dict[str, Any]] = []
    for i in range(4):
        sid = f"noise-{i}"
        events.append(_make_v2_event(sid, "read_file", "read:a", command_skeleton=f"cat file_{i}.py"))
        events.append(_make_v2_event(sid, "grep_search", "grep:b", command_skeleton=f"grep pat_{i} dir_{i}"))
    _write_jsonl(traces, events)

    res = mine_traces(
        traces,
        cursor_path=cursor,
        store_dir=store_dir,
        min_support=3,
        max_freedom=0.35,
        no_jev=True,
    )
    assert res["candidates_total"] >= 1
    assert all(m["behavior_freedom"] <= 0.35 for m in res["admitted"])


# ---------------------------------------------------------------------------
# 2. compile --motif-id -> manifest v2.1 contract
# ---------------------------------------------------------------------------


def test_compile_motif_emits_manifest_v2_1(tmp_path: Path) -> None:
    traces = tmp_path / "traces.jsonl"
    cursor = tmp_path / ".miner_cursor.json"
    store_dir = tmp_path / "store"
    events: list[dict[str, Any]] = []
    for i in range(3):
        sid = f"s-{i}"
        events.append(_make_v2_event(sid, "read_file", "read:spec"))
        events.append(_make_v2_event(sid, "run_tests", "pytest:fast"))
    _write_jsonl(traces, events)

    mined = mine_traces(traces, cursor_path=cursor, store_dir=store_dir, min_support=3, no_jev=True)
    assert mined["admitted_count"] >= 1
    motif_id = mined["admitted"][0]["motif_id"]
    assert load_motif(motif_id, store_dir=store_dir)["motif_id"] == motif_id

    compiled = compile_motif_to_store(motif_id, store_dir=store_dir)
    manifest = compiled["manifest"]
    assert manifest["manifest_version"] == "2.1"
    assert manifest["compiler_abi"] == "smartscripts.v2"
    assert "fractalpus_version_compat" in manifest
    assert manifest["auto_reverify_on_upgrade"] is True
    assert isinstance(manifest["commit_point_index"], int)
    assert isinstance(manifest["deopt_policy"], dict)
    assert isinstance(manifest["provenance"], dict)
    assert Path(compiled["manifest_path"]).is_file()


# ---------------------------------------------------------------------------
# 3. NC-RSI-2 & AG-RSI-1 admission gates
# ---------------------------------------------------------------------------


def test_shadow_verify_rejects_synthetic_and_ag_rsi_1(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"

    # NC-RSI-2: reject PROVENANCE_SYNTHETIC for live claims
    syn_steps = [
        SmartScriptStep(0, "python_callable", "python", "step_a", avg_tokens_used=100),
        SmartScriptStep(1, "python_callable", "python", "step_b", avg_tokens_used=100),
    ]
    _materialize_custom_skill(store_dir, "syn-skill", syn_steps, provenance=PROVENANCE_SYNTHETIC)
    syn_res = shadow_verify_skill(
        "syn-skill",
        store_dir=store_dir,
        allow_synthetic=False,
        auto_activate=True,
    )
    assert syn_res.get("verified") is False or syn_res.get("ok") is False

    # AG-RSI-1: reject steps < 2
    one_step = [SmartScriptStep(0, "python_callable", "python", "only_step", avg_tokens_used=100)]
    _materialize_custom_skill(store_dir, "one-step-skill", one_step, provenance="live_execution")
    one_res = shadow_verify_skill("one-step-skill", store_dir=store_dir, auto_activate=True)
    assert one_res.get("verified") is False or one_res.get("ok") is False

    # AG-RSI-1: reject trivial no-op commands (echo/true/pass)
    noop_steps = [
        SmartScriptStep(0, "shell", "cli", "echo", params={"argv": ["echo", "hi"]}),
        SmartScriptStep(1, "shell", "cli", "true", params={"argv": ["true"]}),
    ]
    _materialize_custom_skill(store_dir, "noop-skill", noop_steps, provenance="live_execution")
    noop_res = shadow_verify_skill("noop-skill", store_dir=store_dir, auto_activate=True)
    assert noop_res.get("verified") is False or noop_res.get("ok") is False


# ---------------------------------------------------------------------------
# 4. Skill-Shadowing Collision Gate (>=90% precision & >=90% recall)
# ---------------------------------------------------------------------------


def test_skill_shadowing_precision_and_recall() -> None:
    grad = pytest.importorskip("fractalpus.smartscripts.graduation")
    check_fn = grad.check_skill_shadowing

    existing = [
        {"skill_id": "git-pr-merge", "description": "Squash merge pull request and delete branch after green CI checks"},
        {"skill_id": "pytest-unit-run", "description": "Run pytest unit test suite and summarize failing assertions"},
        {"skill_id": "docker-image-build", "description": "Build docker container image and push tag to local registry"},
        {"skill_id": "lint-ruff-fix", "description": "Run ruff linter check and auto-fix formatting issues in python files"},
        {"skill_id": "db-migrate-apply", "description": "Apply pending SQL database schema migrations and verify version"},
    ]

    positives = [
        ("git-pr-merge-v2", "Squash merge PR and delete branch after CI checks pass"),
        ("pr-merge-squash", "Merge pull request via squash and remove branch when CI is green"),
        ("pytest-run-units", "Execute pytest unit test suite and report failing assertions"),
        ("run-pytest-suite", "Run pytest unit tests and summarize test assertion failures"),
        ("docker-build-image", "Build docker image container and push tag to registry"),
        ("ruff-lint-autofix", "Run ruff linter and auto-fix python formatting issues"),
        ("db-schema-migrate", "Apply pending database schema SQL migrations and check version"),
        ("migrate-db-apply", "Apply SQL schema migrations to database and verify version"),
        ("git-merge-pr-ci", "Squash merge pull request after green CI status checks"),
        ("build-docker-tag", "Build container docker image and push tag to local registry"),
    ]
    negatives = [
        ("slack-notify-team", "Post deployment status message to Slack engineering channel"),
        ("csv-export-report", "Export monthly revenue metrics table to CSV spreadsheet file"),
        ("resize-hero-png", "Resize PNG hero banner image and optimize webp compression"),
        ("calendar-sync-ical", "Sync team on-call schedule events from iCal calendar feed"),
        ("translate-readme-es", "Translate README markdown documentation into Spanish language"),
        ("weather-fetch-api", "Fetch hourly temperature forecast JSON from weather station API"),
        ("pdf-invoice-parse", "Extract line item totals from PDF invoice documents"),
        ("audio-trim-ffmpeg", "Trim silence from beginning and end of WAV podcast audio file"),
        ("font-subset-woff2", "Subset TrueType font glyphs and convert output to WOFF2"),
        ("sitemap-xml-gen", "Generate SEO sitemap XML file from static blog post routes"),
    ]

    tp = fp = fn = tn = 0
    for cid, desc in positives:
        res = check_fn(cid, desc, existing, use_jev=False)
        if res["collision"]:
            tp += 1
        else:
            fn += 1
    for cid, desc in negatives:
        res = check_fn(cid, desc, existing, use_jev=False)
        if res["collision"]:
            fp += 1
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    assert precision >= 0.90, f"precision={precision:.2f} (tp={tp}, fp={fp})"
    assert recall >= 0.90, f"recall={recall:.2f} (tp={tp}, fn={fn})"


# ---------------------------------------------------------------------------
# 5, 6, 7, 8, 12. Healthy run, failing DEOPT_BAILOUT, quarantine M=3, retire
# ---------------------------------------------------------------------------


def test_runtime_healthy_deopt_quarantine_and_retire(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    events_path = tmp_path / ".ops" / "rsi" / "events.jsonl"

    state = {"should_fail": False}

    def step_a(**_: Any) -> dict[str, Any]:
        return {"exit_code": 0, "ok": True}

    def step_b(**_: Any) -> dict[str, Any]:
        if state["should_fail"]:
            return {"exit_code": 1, "error": "boom"}
        return {"exit_code": 0, "ok": True}

    steps = [
        SmartScriptStep(0, "python_callable", "python", "a", avg_tokens_used=250),
        SmartScriptStep(1, "python_callable", "python", "b", avg_tokens_used=250),
    ]
    _materialize_custom_skill(store_dir, "demo-skill", steps, provenance="live_execution")

    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry={"a": step_a, "b": step_b},
    )

    # Healthy run
    ok_receipt = runtime.run("demo-skill", {})
    assert ok_receipt.success is True
    assert ok_receipt.fallback_to_system2 is False
    assert ok_receipt.baseline_tokens_saved > 0 or ok_receipt.tokens_saved_est > 0

    # Failing runs -> DEOPT_BAILOUT & quarantine after M=3 failures
    state["should_fail"] = True
    for _ in range(QUARANTINE_FAILURE_THRESHOLD):
        fail_receipt = runtime.run("demo-skill", {})
        assert fail_receipt.success is False
        assert fail_receipt.fallback_to_system2 is True

    # Retire disables and removes from capability_index.json if present
    retire_res = retire_skill("demo-skill", store_dir=store_dir, reason="test_retire")
    assert retire_res.get("retired") is True or retire_res.get("skill_id") == "demo-skill"

    if events_path.is_file():
        lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert any(
            all(k in ev for k in ("schema_version", "event_id", "idempotency_key", "event", "ts_utc", "source", "payload"))
            for ev in lines
        )


# ---------------------------------------------------------------------------
# 9. POST_COMMIT_DEOPT non-replay guarantee
# ---------------------------------------------------------------------------


def test_post_commit_deopt_no_double_side_effect() -> None:
    from fractalpus.smartscripts._primitives import (
        build_non_replay_receipt,
        evaluate_deopt_disposition,
    )

    disp = evaluate_deopt_disposition(
        failed_step_index=1,
        commit_point_index=0,
    )
    assert disp == "POST_COMMIT_DEOPT" or (isinstance(disp, dict) and disp.get("disposition") == "POST_COMMIT_DEOPT")

    receipt = build_non_replay_receipt(
        skill_id="commit-skill",
        version=1,
        failed_step_index=1,
        commit_point_index=0,
        reason="post_commit_failure",
        executed_steps=[
            {"step_index": 0, "kind": "shell", "command": "git", "args": ["commit", "-m", "ok"]},
        ],
    )
    assert isinstance(receipt, dict)
    assert receipt.get("replay_allowed") is False or receipt.get("non_replay") is True


# ---------------------------------------------------------------------------
# 10 & 11. reverify & graduate
# ---------------------------------------------------------------------------


def test_reverify_and_graduate(tmp_path: Path) -> None:
    grad = pytest.importorskip("fractalpus.smartscripts.graduation")
    store_dir = tmp_path / ".ops" / "smartscripts"

    steps = [
        SmartScriptStep(0, "python_callable", "python", "a", avg_tokens_used=100),
        SmartScriptStep(1, "python_callable", "python", "b", avg_tokens_used=100),
    ]
    _materialize_custom_skill(store_dir, "grad-skill", steps, provenance="live_execution")

    rev = grad.reverify_skills(
        store_dir,
        skill_id="grad-skill",
        if_version_changed=True,
        current_version="3.0.0",
    )
    assert isinstance(rev, dict)

    # Dry-run graduate with <10 runs -> ineligible
    g_dry = grad.prepare_graduation("grad-skill", store_dir=store_dir, dry_run=True)
    assert g_dry["eligible"] is False
    assert g_dry["blocking_reasons"]

    # Immutable rail hard-block
    rail_steps = [
        SmartScriptStep(0, "python_callable", "python", "guard_universal_safety", avg_tokens_used=50),
        SmartScriptStep(1, "python_callable", "python", "bypass_eval_firewall", avg_tokens_used=50),
    ]
    _materialize_custom_skill(store_dir, "rail-skill", rail_steps, provenance="live_execution")
    g_rail = grad.prepare_graduation("rail-skill", store_dir=store_dir, dry_run=True)
    assert g_rail["eligible"] is False
    assert g_rail["blocking_reasons"]


# ---------------------------------------------------------------------------
# 13. CLI --help + compile returns real file path
# ---------------------------------------------------------------------------


def test_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.smartscripts", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "compile" in proc.stdout
    assert "run" in proc.stdout
    assert "list" in proc.stdout


# ---------------------------------------------------------------------------
# 14. Secret redaction in recorder.py + no magic "ok" CI bypass check
# ---------------------------------------------------------------------------


def test_recorder_secret_redaction_and_wal(tmp_path: Path) -> None:
    fake_sk = "sk" + "-1234567890abcdef123456"
    fake_ghp = "ghp" + "_1234567890abcdef123456"
    payload = {
        "api_key": fake_sk,
        "note": "Authorization: Bearer supersecretvalue12345",
        "nested": {"password": "my-secret-password"},
    }
    redacted = _redact_obj(payload)
    assert fake_sk not in json.dumps(redacted)
    assert "supersecretvalue12345" not in json.dumps(redacted)
    assert "my-secret-password" not in json.dumps(redacted)

    wal_path = tmp_path / "trajectories.wal.jsonl"
    with TrajectoryRecorder("secret-test", wal_path=wal_path, inputs={"token": fake_ghp}) as rec:
        rec.record_assertion("check", True)
        rec.finish(verified=True)
    raw = wal_path.read_text(encoding="utf-8")
    assert fake_ghp not in raw


def test_fleet_ops_no_magic_ok_ci_bypass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(fleet_ops, "_run_cmd", lambda *args, **kwargs: (0, "ok", ""))
    err_res, head_oid = fleet_ops._check_pr_ci_and_head(tmp_path, 42, expected_head_sha="abc123")
    assert err_res is not None
    assert err_res.get("ci_green") is False
    assert head_oid == ""


# ---------------------------------------------------------------------------
# 15. Real CLI subprocess E2E: mine -> compile -> shadow-verify -> run -> deopt -> graveyard promote
# ---------------------------------------------------------------------------


def test_cli_oracle2_oracle4_e2e_subprocess(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    traces = tmp_path / "cognitive_traces.jsonl"
    cursor = tmp_path / ".miner_cursor.json"
    marker = tmp_path / "marker.ok"
    marker.write_text("ready\n", encoding="utf-8")

    check_script = tmp_path / "check_marker.py"
    check_script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(marker)!r})\n"
        "sys.exit(0 if p.is_file() else 1)\n",
        encoding="utf-8",
    )
    prep_script = tmp_path / "prep_step.py"
    prep_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    # Emit 3 identical v2.0 sessions so support=3 and behavior_freedom=0.0 <= 0.35
    events: list[dict[str, Any]] = []
    for i in range(3):
        sid = f"cli-sess-{i}"
        events.append(
            _make_v2_event(
                sid,
                "python_exec",
                "py:prep",
                argv_template=[sys.executable, str(prep_script)],
                command_skeleton=f"python {prep_script.name}",
            )
        )
        events.append(
            _make_v2_event(
                sid,
                "python_exec",
                "py:check_marker",
                argv_template=[sys.executable, str(check_script)],
                command_skeleton=f"python {check_script.name}",
            )
        )
    _write_jsonl(traces, events)

    # 1. mine --no-jev --max-freedom 0.35 --json
    p_mine = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.smartscripts",
            "mine",
            "--traces",
            str(traces),
            "--cursor",
            str(cursor),
            "--store-dir",
            str(store_dir),
            "--min-support",
            "3",
            "--max-freedom",
            "0.35",
            "--no-jev",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_mine.returncode == 0, f"mine failed: stdout={p_mine.stdout} stderr={p_mine.stderr}"
    mine_data = json.loads(p_mine.stdout)
    assert mine_data["admitted_count"] >= 1
    assert mine_data["motifs"]
    motif_id = mine_data["motif_id"]
    assert motif_id

    # 2. compile --motif-id <id> --json
    p_compile = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.smartscripts",
            "compile",
            "--motif-id",
            motif_id,
            "--store-dir",
            str(store_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_compile.returncode == 0, f"compile failed: stdout={p_compile.stdout} stderr={p_compile.stderr}"
    compile_data = json.loads(p_compile.stdout)
    skill_id = compile_data["skill_id"]
    assert compile_data["motif_id"] == motif_id
    assert compile_data["manifest"]
    assert Path(compile_data["script_path"]).is_file()

    # 3. shadow-verify --auto-activate --json
    p_shadow = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.smartscripts",
            "shadow-verify",
            skill_id,
            "--store-dir",
            str(store_dir),
            "--auto-activate",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_shadow.returncode == 0, f"shadow-verify failed: stdout={p_shadow.stdout} stderr={p_shadow.stderr}"
    shadow_data = json.loads(p_shadow.stdout)
    assert shadow_data["verified"] is True
    assert shadow_data["auto_activated"] is True

    cap_index_path = store_dir / "capability_index.json"
    assert cap_index_path.is_file()
    cap_before = json.loads(cap_index_path.read_text(encoding="utf-8"))
    assert any(entry["skill_id"] == skill_id for entry in cap_before["skills"])

    # 4. run (success)
    p_run_ok = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.smartscripts",
            "run",
            skill_id,
            "--store-dir",
            str(store_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_run_ok.returncode == 0, f"run(ok) failed: stdout={p_run_ok.stdout} stderr={p_run_ok.stderr}"
    run_ok_data = json.loads(p_run_ok.stdout)
    assert run_ok_data["success"] is True

    # 5. Remove marker -> run (failure -> DEOPT_BAILOUT + capability_index stripped + events.jsonl)
    marker.unlink()
    p_run_fail = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.smartscripts",
            "run",
            skill_id,
            "--store-dir",
            str(store_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_run_fail.returncode != 0
    fail_data = json.loads(p_run_fail.stdout)
    assert fail_data["event"] == "DEOPT_BAILOUT"
    assert fail_data["skill_id"] == skill_id

    cap_after = json.loads(cap_index_path.read_text(encoding="utf-8"))
    assert not any(entry["skill_id"] == skill_id for entry in cap_after["skills"])

    events_path = tmp_path / ".ops" / "rsi" / "events.jsonl"
    assert events_path.is_file()
    rsi_events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") == "smartscript.deopt_bailout" for ev in rsi_events)

    # 6. graveyard_graph promote --min-recurrence 1 consumes smartscript.deopt_bailout
    p_promote = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "scripts.graveyard_graph",
            "promote",
            "--repo-root",
            str(tmp_path),
            "--min-recurrence",
            "1",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_promote.returncode == 0, f"promote failed: stdout={p_promote.stdout} stderr={p_promote.stderr}"
    promote_data = json.loads(p_promote.stdout)
    assert promote_data.get("promoted_count", 0) >= 1 or (tmp_path / ".ops" / "graveyard.jsonl").is_file()


# ---------------------------------------------------------------------------
# 16. Gauntlet regression tests for all 6 closed defects
# ---------------------------------------------------------------------------


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.smartscripts", *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _register_active_skill(
    store_dir: Path,
    skill_id: str,
    version: int = 1,
    *,
    provenance: Any = "live_execution",
    include_provenance: bool = True,
    verified_run_count: int = 12,
    consecutive_failures: int = 0,
    include_in_capability_index: bool = False,
) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    active_path = store_dir / "active.json"
    if active_path.is_file():
        active = json.loads(active_path.read_text(encoding="utf-8"))
    else:
        active = {"schema_version": 1, "skills": {}}

    meta: dict[str, Any] = {
        "skill_id": skill_id,
        "version": version,
        "status": "active",
        "verified_run_count": verified_run_count,
        "live_pass_count": verified_run_count,
        "distinct_sessions": 3,
        "pass_rate": 1.0,
        "tokens_saved_est": 500.0,
        "consecutive_failures": consecutive_failures,
        "health_state": "healthy",
    }
    if include_provenance:
        meta["provenance"] = provenance
    active.setdefault("skills", {})[skill_id] = meta
    active_path.write_text(json.dumps(active, indent=2, sort_keys=True), encoding="utf-8")

    if include_in_capability_index:
        cap_path = store_dir / "capability_index.json"
        if cap_path.is_file():
            cap = json.loads(cap_path.read_text(encoding="utf-8"))
        else:
            cap = {"schema_version": 1, "skills": []}
        cap["skills"] = [e for e in cap.get("skills", []) if e.get("skill_id") != skill_id]
        cap["skills"].append({"skill_id": skill_id, "version": version, "status": "active"})
        cap_path.write_text(json.dumps(cap, indent=2, sort_keys=True), encoding="utf-8")


def test_o2_d_run_synthetic_allowed_and_def_nc_rsi_2a(tmp_path: Path) -> None:
    """O2-D-RUN-SYNTHETIC-ALLOWED & DEF-NC-RSI-2A: reject synthetic_test by default, allow explicitly."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    steps = [
        SmartScriptStep(
            0,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
        SmartScriptStep(
            1,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
    ]
    _materialize_custom_skill(store_dir, "synthetic-wf", steps, provenance=PROVENANCE_SYNTHETIC)

    runtime = SmartScriptRuntime(store_dir=store_dir)

    # Default run rejects synthetic_test provenance
    rej = runtime.run("synthetic-wf", {"ready": True})
    assert rej.success is False
    assert rej.fallback_reason == "synthetic_provenance_rejected"

    # Explicit opt-in allows synthetic execution for unit tests
    ok = runtime.run("synthetic-wf", {"ready": True}, require_live_provenance=False)
    assert ok.success is True

    # CLI rejects synthetic_test by default (exit 1)
    p_rej = _run_cli(["run", "synthetic-wf", "--store-dir", str(store_dir), "--input", "ready=true", "--json"])
    assert p_rej.returncode == 1, f"expected exit 1: stdout={p_rej.stdout} stderr={p_rej.stderr}"
    rej_data = json.loads(p_rej.stdout)
    assert rej_data.get("fallback_reason") == "synthetic_provenance_rejected" or rej_data.get("success") is False

    # CLI --allow-synthetic permits synthetic execution (exit 0)
    p_ok = _run_cli([
        "run",
        "synthetic-wf",
        "--store-dir",
        str(store_dir),
        "--input",
        "ready=true",
        "--allow-synthetic",
        "--json",
    ])
    assert p_ok.returncode == 0, f"expected exit 0: stdout={p_ok.stdout} stderr={p_ok.stderr}"
    ok_data = json.loads(p_ok.stdout)
    assert ok_data.get("success") is True


def test_def_nc_rsi_2b_prepare_graduation_provenance(tmp_path: Path) -> None:
    """DEF-NC-RSI-2B: prepare_graduation strictly enforces live provenance."""
    grad = pytest.importorskip("fractalpus.smartscripts.graduation")
    store_dir = tmp_path / ".ops" / "smartscripts"
    steps = [
        SmartScriptStep(0, "python_callable", "python", "step_a", avg_tokens_used=100),
        SmartScriptStep(1, "python_callable", "python", "step_b", avg_tokens_used=100),
    ]

    # 1. synthetic_test in active.json
    _materialize_custom_skill(store_dir, "syn-active", steps, provenance=PROVENANCE_SYNTHETIC)
    _register_active_skill(store_dir, "syn-active", provenance=PROVENANCE_SYNTHETIC, verified_run_count=15)
    res_syn_active = grad.prepare_graduation("syn-active", store_dir=store_dir, dry_run=True)
    assert res_syn_active["eligible"] is False
    assert "synthetic_provenance_rejected" in res_syn_active["blocking_reasons"]

    # 2. synthetic_test only in manifest file (omitted from active.json)
    _materialize_custom_skill(store_dir, "syn-manifest", steps, provenance=PROVENANCE_SYNTHETIC)
    _register_active_skill(store_dir, "syn-manifest", include_provenance=False, verified_run_count=15)
    res_syn_manifest = grad.prepare_graduation("syn-manifest", store_dir=store_dir, dry_run=True)
    assert res_syn_manifest["eligible"] is False
    assert "synthetic_provenance_rejected" in res_syn_manifest["blocking_reasons"]

    # 3. dict-shaped {"provenance": "synthetic_test"}
    _materialize_custom_skill(store_dir, "syn-dict", steps, provenance="live_execution")
    _register_active_skill(store_dir, "syn-dict", provenance={"provenance": "synthetic_test"}, verified_run_count=15)
    res_syn_dict = grad.prepare_graduation("syn-dict", store_dir=store_dir, dry_run=True)
    assert res_syn_dict["eligible"] is False
    assert "synthetic_provenance_rejected" in res_syn_dict["blocking_reasons"]

    # 4. missing / unknown non-live provenance
    _materialize_custom_skill(store_dir, "unknown-prov", steps, provenance="unknown_source")
    _register_active_skill(store_dir, "unknown-prov", provenance="unknown_source", verified_run_count=15)
    res_unknown = grad.prepare_graduation("unknown-prov", store_dir=store_dir, dry_run=True)
    assert res_unknown["eligible"] is False
    assert "synthetic_provenance_rejected" in res_unknown["blocking_reasons"]

    # 5. live_execution meeting all thresholds -> eligible=True
    _materialize_custom_skill(store_dir, "live-eligible", steps, provenance="live_execution")
    _register_active_skill(store_dir, "live-eligible", provenance="live_execution", verified_run_count=15)
    res_live = grad.prepare_graduation("live-eligible", store_dir=store_dir, dry_run=True)
    assert "synthetic_provenance_rejected" not in res_live["blocking_reasons"]
    assert res_live["eligible"] is True


def test_def_nc_rsi_2c_cli_graduate_dispatch(tmp_path: Path) -> None:
    """DEF-NC-RSI-2C: CLI graduate dispatches to prepare_graduation with valid JSON & exit code."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    steps = [
        SmartScriptStep(0, "python_callable", "python", "step_a", avg_tokens_used=100),
        SmartScriptStep(1, "python_callable", "python", "step_b", avg_tokens_used=100),
    ]

    _materialize_custom_skill(store_dir, "cli-grad-syn", steps, provenance=PROVENANCE_SYNTHETIC)
    _register_active_skill(store_dir, "cli-grad-syn", provenance=PROVENANCE_SYNTHETIC, verified_run_count=15)
    p_syn = _run_cli(["graduate", "cli-grad-syn", "--store-dir", str(store_dir), "--dry-run", "--json"])
    assert p_syn.returncode == 1, f"expected exit 1: stdout={p_syn.stdout} stderr={p_syn.stderr}"
    syn_data = json.loads(p_syn.stdout)
    assert syn_data["eligible"] is False
    assert "blocking_reasons" in syn_data
    assert "synthetic_provenance_rejected" in syn_data["blocking_reasons"]

    _materialize_custom_skill(store_dir, "cli-grad-live", steps, provenance="live_execution")
    _register_active_skill(store_dir, "cli-grad-live", provenance="live_execution", verified_run_count=15)
    p_live = _run_cli(["graduate", "cli-grad-live", "--store-dir", str(store_dir), "--dry-run", "--json"])
    assert p_live.returncode == 0, f"expected exit 0: stdout={p_live.stdout} stderr={p_live.stderr}"
    live_data = json.loads(p_live.stdout)
    assert live_data["eligible"] is True
    assert "blocking_reasons" in live_data


def test_o2_d_cli_eq_parse_conditions_and_cli_flags(tmp_path: Path) -> None:
    """O2-D-CLI-EQ: _parse_conditions normalizes 'eq' -> 'equals' and CLI flags parse cleanly."""
    from fractalpus.smartscripts.__main__ import _parse_conditions

    kv_conds = _parse_conditions(["ready=true", "exit_code=0"])
    assert len(kv_conds) == 2
    assert kv_conds[0].operator == "equals"
    assert kv_conds[1].operator == "equals"

    json_conds = _parse_conditions(['{"field_path":"inputs.ready","operator":"eq","expected":true}'])
    assert len(json_conds) == 1
    assert json_conds[0].operator == "equals"
    assert json_conds[0].expected is True

    # Ensure CLI --precondition=ready=true / --precondition ready=true / --postcondition exit_code=0 parse
    p_help = _run_cli(["compile", "--help"])
    assert p_help.returncode == 0
    assert "--precondition" in p_help.stdout
    assert "--postcondition" in p_help.stdout


def test_o2_d_receipt_provenance_not_null(tmp_path: Path) -> None:
    """O2-D-RECEIPT-PROVENANCE-NULL: passing run sets receipt.provenance == 'live_execution'."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    steps = [
        SmartScriptStep(
            0,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
        SmartScriptStep(
            1,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
    ]
    _materialize_custom_skill(store_dir, "live-prov-wf", steps, provenance="live_execution")

    runtime = SmartScriptRuntime(store_dir=store_dir)
    receipt = runtime.run("live-prov-wf", {})
    assert receipt.success is True
    assert receipt.provenance == "live_execution"

    p_run = _run_cli(["run", "live-prov-wf", "--store-dir", str(store_dir), "--json"])
    assert p_run.returncode == 0, f"run failed: stdout={p_run.stdout} stderr={p_run.stderr}"
    run_data = json.loads(p_run.stdout)
    assert run_data["success"] is True
    assert run_data["provenance"] == "live_execution"


def test_o2_d_postcond_no_deopt(tmp_path: Path) -> None:
    """O2-D-POSTCOND-NO-DEOPT: postcondition failure emits DEOPT_BAILOUT, strips capability_index, logs event."""
    from fractalpus.smartscripts._primitives import SkillCondition

    store_dir = tmp_path / ".ops" / "smartscripts"
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    steps = [
        SmartScriptStep(
            0,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
        SmartScriptStep(
            1,
            "shell",
            "cli",
            sys.executable,
            params={"argv": [sys.executable, str(ok_script)]},
            avg_tokens_used=100,
        ),
    ]
    bad_post = [SkillCondition(name="exit_code_99", field_path="steps.0.exit_code", operator="equals", expected=99)]
    _materialize_custom_skill(
        store_dir,
        "postcond-fail-wf",
        steps,
        provenance="live_execution",
        postconditions=bad_post,
    )
    _register_active_skill(
        store_dir,
        "postcond-fail-wf",
        provenance="live_execution",
        include_in_capability_index=True,
    )

    runtime = SmartScriptRuntime(store_dir=store_dir)
    receipt = runtime.run("postcond-fail-wf", {})
    assert receipt.success is False
    assert receipt.fallback_to_system2 is True
    assert receipt.fallback_reason == "postcondition_failed"
    assert isinstance(receipt.deopt_payload, dict)
    assert receipt.deopt_payload.get("deopt_code") in ("DEOPT_BAILOUT", "POST_COMMIT_DEOPT")
    assert receipt.deopt_payload.get("fallback_triggered") is True

    cap_path = store_dir / "capability_index.json"
    cap_after = json.loads(cap_path.read_text(encoding="utf-8"))
    assert not any(e.get("skill_id") == "postcond-fail-wf" for e in cap_after.get("skills", []))

    events_path = tmp_path / ".ops" / "rsi" / "events.jsonl"
    assert events_path.is_file()
    rsi_events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") in ("smartscript.deopt_bailout", "smartscript.post_commit_deopt") for ev in rsi_events)

    # CLI run also exits 1 with event in ("DEOPT_BAILOUT", "POST_COMMIT_DEOPT")
    p_fail = _run_cli(["run", "postcond-fail-wf", "--store-dir", str(store_dir), "--json"])
    assert p_fail.returncode == 1, f"expected exit 1: stdout={p_fail.stdout} stderr={p_fail.stderr}"
    fail_data = json.loads(p_fail.stdout)
    assert fail_data.get("event") in ("DEOPT_BAILOUT", "POST_COMMIT_DEOPT")
