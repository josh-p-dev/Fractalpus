"""Behavioral E2E tests for live Procedural Cerebellum daemon (#2088)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.ghost_hands.cerebellum_daemon import (
    CerebellumDistillerDaemon,
    DAEMON_STATE_FILENAME,
    HostedJevDriftResolverAdapter,
    LiveTrajectoryRecorder,
    PlaybookStore,
    SelfHealingReplayRunner,
    TRAJECTORIES_FILENAME,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    BrowserAnchor,
    CliAnchor,
    DesktopAnchor,
    PlaybookIntegrityError,
)


def _record_recurring_search_workflow(
    recorder: LiveTrajectoryRecorder,
    *,
    anchor_hash: str = "a1b2c3d4e5f60708",
    queries: tuple[str, ...] = ("alpha", "beta"),
) -> list[str]:
    tids: list[str] = []
    for query in queries:
        tid = recorder.start_trajectory(
            "search_and_verify",
            inputs={"query": query},
            provenance="live_execution",
            source_tier="system2_llm",
        )
        recorder.record_step(
            tid,
            modality="browser",
            action="navigate",
            params={"url": f"http://localhost:3000/search?q={query}"},
            browser_anchor=BrowserAnchor(
                url_pattern=f"http://localhost:3000/search?q={query}",
                css_selector="#results-panel",
                ax_role="region",
                ax_name="Results",
                pixel_hash_anchor=anchor_hash,
                max_pixel_hamming=4,
            ),
            expected_outputs={"loaded": True},
            outputs={"loaded": True},
        )
        recorder.record_step(
            tid,
            modality="desktop",
            action="click",
            params={"label": "Refresh"},
            desktop_anchor=DesktopAnchor(
                window_title_pattern="Local Viewer",
                process_name="viewer.exe",
                uia_automation_id="btn-refresh",
                uia_name="Refresh",
                uia_control_type="Button",
                pixel_hash_anchor="0011223344556677",
                max_pixel_hamming=4,
            ),
            expected_outputs={"refreshed": True},
            outputs={"refreshed": True},
        )
        recorder.record_step(
            tid,
            modality="cli",
            action="exec",
            params={"command": "echo status=ok"},
            cli_anchor=CliAnchor(
                argv=["echo", "status=ok"],
                expected_exit_code=0,
                stdout_contains="status=ok",
            ),
            expected_outputs={"status": "ok"},
            outputs={"status": "ok"},
        )
        traj = recorder.finish_trajectory(tid, outputs={"status": "ok"}, verified=True)
        tids.append(traj.trajectory_id)
    return tids


def test_recorder_redacts_secrets_and_raw_captures_before_persistence(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)

    synthetic_openai = "sk-" + "supersecretvalue12345"
    synthetic_gh = "ghp_" + "secretToken99999"
    synthetic_user_path = "C:" + "\\Users\\" + "alice"
    synthetic_capture = synthetic_user_path + "\\frame.cul-capture.png"

    tid = recorder.start_trajectory(
        "privacy_check",
        inputs={
            "api_key": synthetic_openai,
            "password": "my-plain-password",
            "note": "Authorization: Bearer tok_live_987654321",
        },
    )
    recorder.record_step(
        tid,
        modality="browser",
        action="navigate",
        params={
            "url": "http://localhost:8080/dashboard",
            "image": b"\x89PNG\r\n\x1a\nrawbytes",
            "screenshot": "data:image/png;base64,iVBORw0KGgo=",
            "capture_file": synthetic_capture,
        },
        browser_anchor=BrowserAnchor(
            url_pattern="http://localhost:8080/dashboard",
            css_selector="#main",
            pixel_hash_anchor="1122334455667788",
        ),
        outputs={"ok": True},
    )
    recorder.finish_trajectory(tid, outputs={"token": synthetic_gh}, verified=True)

    log_path = state_dir / TRAJECTORIES_FILENAME
    assert log_path.is_file()
    raw_text = log_path.read_text(encoding="utf-8")

    # No secrets, raw image URIs, or private user capture paths may exist on disk.
    for forbidden in (
        synthetic_openai,
        "my-plain-password",
        "tok_live_987654321",
        synthetic_gh,
        "data:image/png",
        "frame.cul-capture.png",
        "Users\\alice",
        "rawbytes",
    ):
        assert forbidden not in raw_text


def test_distill_and_steady_state_zero_dollar_sub50ms_replay(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)
    _record_recurring_search_workflow(recorder, anchor_hash="a1b2c3d4e5f60708")

    daemon = CerebellumDistillerDaemon(
        recorder=recorder,
        state_dir=state_dir,
        repo_root=tmp_path,
        min_support=2,
    )
    cycle = daemon.run_distillation_cycle()
    assert cycle.clusters_found == 1
    assert len(cycle.playbooks_compiled) == 1
    assert cycle.compile_errors == []

    # Atomic state persisted to daemon_state.json
    state_file = state_dir / DAEMON_STATE_FILENAME
    assert state_file.is_file()
    persisted_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted_state["cycle_count"] == 1

    playbook_id = cycle.playbooks_compiled[0]
    # Reload store from disk to prove persistence & SHA-256 seal integrity.
    reloaded_store = PlaybookStore(state_dir / "playbooks")
    pb = reloaded_store.get(playbook_id)
    assert pb is not None
    seal_ok, seal_reason = pb.verify_seal()
    assert seal_ok is True, seal_reason

    # Subsequent distillation cycle skips already-compiled fingerprint.
    cycle2 = daemon.run_distillation_cycle()
    assert cycle2.playbooks_compiled == []
    assert playbook_id in cycle2.playbooks_skipped

    # Steady-state replay must be $0, 0 tokens, <50ms, and zero Jev escalations.
    vision_calls: list[dict] = []

    def _unexpected_vision(payload: dict) -> dict:
        vision_calls.append(payload)
        raise AssertionError("Vision resolver must NOT be called during steady-state replay")

    runner = SelfHealingReplayRunner(store=reloaded_store, vision_client=_unexpected_vision)

    def _exec(step, inputs, outputs):
        if step.modality == "browser":
            return {
                "ok": True,
                "observed_url": step.browser_anchor.url_pattern,
                "observed_pixel_hash": step.browser_anchor.pixel_hash_anchor,
                "outputs": {"loaded": True},
            }
        if step.modality == "desktop":
            return {
                "ok": True,
                "observed_pixel_hash": step.desktop_anchor.pixel_hash_anchor,
                "outputs": {"refreshed": True},
            }
        return {"ok": True, "exit_code": 0, "stdout": "status=ok", "outputs": {"status": "ok"}}

    receipt = runner.replay(playbook_id, {"query": "gamma"}, step_executor=_exec)
    assert receipt.verified is True
    assert receipt.healed is False
    assert receipt.drift_detected is False
    assert receipt.tokens_used == 0
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.under_50ms_sla is True
    assert receipt.elapsed_ms < 50.0
    assert receipt.execution_tier == "local_deterministic_smartscript"
    assert vision_calls == []


def test_drift_triggers_hosted_jev_healing_updates_anchor_and_returns_to_zero_dollar(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)
    _record_recurring_search_workflow(recorder, anchor_hash="a1b2c3d4e5f60708")

    daemon = CerebellumDistillerDaemon(recorder=recorder, state_dir=state_dir, repo_root=tmp_path)
    cycle = daemon.run_distillation_cycle()
    playbook_id = cycle.playbooks_compiled[0]
    store = PlaybookStore(state_dir / "playbooks")

    new_hash = "0f1e2d3c4b5a6978"
    jev_calls: list[dict] = []

    def _mock_hosted_jev_vision(payload: dict) -> dict:
        jev_calls.append(payload)
        return {
            "resolved": True,
            "model_id": HOSTED_JEV_MODEL_ID,
            "call_id": "jev-test-drift-001",
            "input_tokens": 1200,
            "output_tokens": 0,
            "latency_ms": 18.4,
            "anchor_patch": {"pixel_hash_anchor": new_hash},
            "reason": "re-anchored drifted UI region",
        }

    runner = SelfHealingReplayRunner(store=store, vision_client=_mock_hosted_jev_vision)

    # UI now renders new_hash instead of original anchor_hash.
    def _drifted_exec(step, inputs, outputs):
        if step.modality == "browser":
            return {
                "ok": True,
                "observed_url": step.browser_anchor.url_pattern,
                "observed_pixel_hash": new_hash,
                "outputs": {"loaded": True},
            }
        if step.modality == "desktop":
            return {
                "ok": True,
                "observed_pixel_hash": step.desktop_anchor.pixel_hash_anchor,
                "outputs": {"refreshed": True},
            }
        return {"ok": True, "exit_code": 0, "stdout": "status=ok", "outputs": {"status": "ok"}}

    # First replay detects drift, escalates to hosted jev-1.16.0, heals & re-seals playbook.
    heal_receipt = runner.replay(playbook_id, {"query": "delta"}, step_executor=_drifted_exec)
    assert len(jev_calls) == 1
    assert jev_calls[0]["drift_kind"] == "pixel_hash_delta"
    assert heal_receipt.verified is True
    assert heal_receipt.drift_detected is True
    assert heal_receipt.drift_kind == "pixel_hash_delta"
    assert heal_receipt.healed is True
    assert heal_receipt.version == 2
    assert heal_receipt.previous_version == 1
    assert heal_receipt.resolver_kind == "hosted_api"
    assert heal_receipt.model_id == HOSTED_JEV_MODEL_ID
    assert heal_receipt.jev_call_id == "jev-test-drift-001"
    assert heal_receipt.tokens_used == 1200
    expected_cost = float(estimate_hosted_jev_cost_usd(1200, 0) or 0.0)
    assert heal_receipt.estimated_cost_usd == pytest.approx(expected_cost, rel=1e-6)
    assert heal_receipt.estimated_cost_usd > 0.0
    assert heal_receipt.updated_anchor_hash == new_hash
    assert heal_receipt.heal_provenance is not None

    # Verify persisted playbook is re-sealed with new anchor hash.
    healed_pb = PlaybookStore(state_dir / "playbooks").get(playbook_id)
    assert healed_pb is not None
    assert healed_pb.version == 2
    assert healed_pb.verify_seal()[0] is True
    assert healed_pb.steps[0].browser_anchor.pixel_hash_anchor == new_hash

    # Second replay runs at $0 / 0 tokens / <50ms with NO further Jev escalation!
    second_receipt = runner.replay(playbook_id, {"query": "epsilon"}, step_executor=_drifted_exec)
    assert len(jev_calls) == 1  # Still only 1 escalation total
    assert second_receipt.verified is True
    assert second_receipt.drift_detected is False
    assert second_receipt.healed is False
    assert second_receipt.tokens_used == 0
    assert second_receipt.estimated_cost_usd == 0.0
    assert second_receipt.under_50ms_sla is True
    assert second_receipt.execution_tier == "local_deterministic_smartscript"


def test_unkeyed_hosted_jev_resolver_falls_back_honestly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("TYPESAFE_API_KEY", "JEV_API_KEY", "FRACTALPUS_JEV_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)
    _record_recurring_search_workflow(recorder, anchor_hash="a1b2c3d4e5f60708")
    daemon = CerebellumDistillerDaemon(recorder=recorder, state_dir=state_dir, repo_root=tmp_path)
    playbook_id = daemon.run_distillation_cycle().playbooks_compiled[0]
    store = PlaybookStore(state_dir / "playbooks")

    runner = SelfHealingReplayRunner(store=store)

    def _drifted_exec(step, inputs, outputs):
        if step.modality == "browser":
            return {
                "ok": True,
                "observed_url": step.browser_anchor.url_pattern,
                "observed_pixel_hash": "ffffffffffffffff",
                "outputs": {"loaded": True},
            }
        return {"ok": True, "outputs": {"refreshed": True, "status": "ok"}}

    receipt = runner.replay(playbook_id, {"query": "fallback"}, step_executor=_drifted_exec)
    assert receipt.verified is False
    assert receipt.drift_detected is True
    assert receipt.healed is False
    assert receipt.fallback_used is True
    assert receipt.fallback_reason == "jev_api_key_missing"
    assert receipt.tokens_used == 0
    assert receipt.estimated_cost_usd == 0.0


def test_tier_b_steps_are_quarantined_and_blocked_from_compilation(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)

    tier_b_cases = [
        (
            "checkout_payment",
            "browser",
            "click",
            {"label": "Submit Payment"},
            BrowserAnchor(url_pattern="https://shop.example.com/checkout", css_selector="#pay-now"),
            None,
        ),
        (
            "destructive_rm",
            "cli",
            "exec",
            {"command": "rm -rf /important"},
            None,
            CliAnchor(argv=["rm", "-rf", "/important"]),
        ),
        (
            "auth_mfa_wall",
            "browser",
            "type",
            {"label": "Enter OTP authenticator code"},
            BrowserAnchor(url_pattern="https://app.example.com/auth/mfa", css_selector="#otp"),
            None,
        ),
        (
            "external_post",
            "browser",
            "click",
            {"action": "publish_post", "label": "Publish Post"},
            BrowserAnchor(url_pattern="https://social.example.com/post", css_selector="#publish"),
            None,
        ),
    ]

    for wf_name, modality, action, params, b_anchor, c_anchor in tier_b_cases:
        for idx in range(2):
            tid = recorder.start_trajectory(wf_name, inputs={"run": idx})
            recorder.record_step(
                tid,
                modality=modality,
                action=action,
                params=params,
                browser_anchor=b_anchor,
                cli_anchor=c_anchor,
                outputs={"ok": True},
            )
            traj = recorder.finish_trajectory(tid, outputs={"ok": True}, verified=True)
            assert traj.metadata.get("tier_b_quarantined") is True

    assert recorder.quarantined_count == len(tier_b_cases) * 2

    daemon = CerebellumDistillerDaemon(recorder=recorder, state_dir=state_dir, repo_root=tmp_path, min_support=2)
    cycle = daemon.run_distillation_cycle()
    assert cycle.playbooks_compiled == []
    assert cycle.clusters_found == 0
    assert cycle.trajectories_quarantined == len(tier_b_cases) * 2
    assert daemon.store.count() == 0


def test_playbook_store_rejects_tampered_seal(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)
    _record_recurring_search_workflow(recorder)
    daemon = CerebellumDistillerDaemon(recorder=recorder, state_dir=state_dir, repo_root=tmp_path)
    playbook_id = daemon.run_distillation_cycle().playbooks_compiled[0]

    store = PlaybookStore(state_dir / "playbooks")
    tampered = store.get(playbook_id)
    assert tampered is not None
    tampered.steps[0].params["url"] = "http://evil.example.com"
    with pytest.raises(PlaybookIntegrityError):
        store.register(tampered)


def test_background_daemon_lifecycle_graceful_stop(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)
    _record_recurring_search_workflow(recorder)

    daemon = CerebellumDistillerDaemon(
        recorder=recorder,
        state_dir=state_dir,
        repo_root=tmp_path,
        poll_interval_sec=0.05,
    )
    daemon.start()
    try:
        assert daemon.is_running is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and daemon.store.count() == 0:
            time.sleep(0.05)
        assert daemon.store.count() == 1
    finally:
        daemon.stop(timeout=2.0)

    assert daemon.is_running is False
    status = daemon.status()
    assert status["running"] is False
    assert status["playbooks_count"] == 1
    assert status["cycle_count"] >= 1


def test_cli_drop_in_command_discovery_and_e2e_flow(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    discover_commands(reload=True)
    spec = get_command_spec("gh-cerebellum")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    state_dir = str(tmp_path / ".ops" / "cerebellum")

    args_rec = parser.parse_args(["gh-cerebellum", "record-demo", "--state-dir", state_dir, "--repeats", "2", "--json"])
    assert args_rec.func(args_rec) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["ok"] is True
    assert rec_out["recorded_count"] == 2

    args_distill = parser.parse_args(["gh-cerebellum", "distill", "--state-dir", state_dir, "--json"])
    assert args_distill.func(args_distill) == 0
    distill_out = json.loads(capsys.readouterr().out)
    assert distill_out["ok"] is True
    assert len(distill_out["playbooks_compiled"]) == 1
    playbook_id = distill_out["playbooks_compiled"][0]

    args_status = parser.parse_args(["gh-cerebellum", "status", "--state-dir", state_dir, "--json"])
    assert args_status.func(args_status) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["playbooks_count"] == 1

    args_replay = parser.parse_args([
        "gh-cerebellum",
        "replay",
        "--state-dir",
        state_dir,
        "--playbook-id",
        playbook_id,
        "--inputs",
        json.dumps({"query": "cli-test"}),
        "--json",
    ])
    assert args_replay.func(args_replay) == 0
    replay_out = json.loads(capsys.readouterr().out)
    assert replay_out["verified"] is True
    assert replay_out["tokens_used"] == 0
    assert replay_out["estimated_cost_usd"] == 0.0
    assert replay_out["under_50ms_sla"] is True

    # Ensure adapter export stays importable and honest.
    adapter = HostedJevDriftResolverAdapter()
    assert adapter.model_id == HOSTED_JEV_MODEL_ID
