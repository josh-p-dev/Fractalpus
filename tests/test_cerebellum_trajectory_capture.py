"""Behavioral delta gate tests for live CUL trajectory capture -> Cerebellum distillation."""

from __future__ import annotations

import asyncio
import http.server
import importlib
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_executor import (
    TAB_STATUS_COMPLETED,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
    LoopbackHttpTransport,
)
from fractalpus.ghost_hands.cerebellum_daemon import (
    DAEMON_STATE_FILENAME,
    CerebellumDistillerDaemon,
    append_ghost_hands_outcome_record,
    build_ghost_hands_trajectory_record,
    outcome_record_to_trajectory,
    redact_sensitive_payload,
)
from fractalpus.ghost_hands.ghost_hands import GhostHands, GhostHandsConfig
from fractalpus.ghost_hands.tier_policy import SignedLoopbackGrant, TierPolicy
from fractalpus.ghost_hands.trace_validator import validate_ghost_hands_trajectory_record


class _LoopbackPageHandler(http.server.BaseHTTPRequestHandler):
    """Serve simple deterministic HTML pages for loopback E2E verification."""

    def do_GET(self) -> None:  # noqa: N802
        pages = {
            "/flow-a": "<html><head><title>Flow A</title></head><body><h1>Flow A OK</h1></body></html>",
            "/flow-b": "<html><head><title>Flow B</title></head><body><h1>Flow B OK</h1></body></html>",
            "/flow-c": "<html><head><title>Flow C</title></head><body><h1>Flow C OK</h1></body></html>",
        }
        body = pages.get(self.path, "<html><head><title>Not Found</title></head><body>missing</body></html>")
        status = 200 if self.path in pages else 404
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None


@pytest.fixture()
def loopback_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackPageHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_loopback_flows_capture_ingest_idempotent_and_distill(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    # 1. Execute two verified loopback flows via BrowserExecutor (matching workflow for clustering).
    async def _run_browser_executor_flows() -> list[Any]:
        results = []
        for path in ("/flow-a", "/flow-b"):
            grant = SignedLoopbackGrant.mint("127.0.0.1", port)
            cfg = BrowserExecutorConfig(
                ops_dir=ops_dir,
                allow_loopback=True,
                loopback_grant=grant,
            )
            executor = BrowserExecutor(
                transport=LoopbackHttpTransport(loopback_grant=grant),
                config=cfg,
            )
            try:
                res = await executor.execute_task(
                    BrowserTask(
                        url=f"{base_url}{path}",
                        action="extract",
                        selector="h1",
                        context={"is_local_or_staging": True},
                    )
                )
                results.append(res)
            finally:
                await executor.close()
        return results

    exec_results = asyncio.run(_run_browser_executor_flows())
    assert len(exec_results) == 2
    assert all(r.status == TAB_STATUS_COMPLETED for r in exec_results)

    # 2. Execute a third verified loopback flow via GhostHands.browse_swarm.
    def _loopback_transport(tab: dict[str, Any]) -> dict[str, Any]:
        url = str(tab.get("url") or tab.get("target") or "")
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"status": "ok", "status_code": int(resp.status), "content": body}

    gh = GhostHands(
        GhostHandsConfig(
            repo_root=tmp_path,
            outcomes_log_path=".ops/ghost_hands_outcomes.jsonl",
        ),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh_res = gh.browse_swarm(
        [f"{base_url}/flow-c"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=_loopback_transport,
    )
    assert gh_res["ok"] is True
    assert gh_res["executed_count"] == 1

    # 3. Verify 3 validated trajectory records landed in .ops/ghost_hands_outcomes.jsonl with zero leaks.
    records = _read_jsonl(outcomes_path)
    assert len(records) == 3
    for rec in records:
        verdict = validate_ghost_hands_trajectory_record(rec)
        assert verdict["valid"] is True, f"Invalid trajectory record: {verdict}"
        assert rec["surface"] == "browser"
        assert isinstance(rec["action_sequence"], list) and len(rec["action_sequence"]) >= 1
        assert isinstance(rec["dom_or_ax_anchors"], (list, dict))
        assert rec["outcome_verified"] is True

    # 4. Run CerebellumDistillerDaemon and verify 0 -> 3 ingestion, distillation, and idempotency.
    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    assert daemon.status()["ingested_trajectories"] == 0

    report1 = daemon.run_distillation_cycle()
    assert report1.new_outcomes_ingested == 3
    assert report1.ingested_trajectories == 3
    assert len(report1.playbooks_compiled) >= 1
    assert daemon.store.count() >= 1

    state_disk = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk["ingested_trajectories"] == 3
    assert len(state_disk["seen_outcome_record_ids"]) == 3

    # Re-running cycle must be strictly idempotent (stays at 3).
    report2 = daemon.run_distillation_cycle()
    assert report2.new_outcomes_ingested == 0
    assert report2.ingested_trajectories == 3

    state_disk_after = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk_after["ingested_trajectories"] == 3


def test_trajectory_capture_redacts_secrets_images_and_host_paths(tmp_path: Path) -> None:
    outcomes_path = tmp_path / ".ops" / "ghost_hands_outcomes.jsonl"
    fake_api_key = "sk" + "-" + "syntheticKey123456"
    fake_pat = "ghp" + "_" + "syntheticTok1234567890"
    fake_pwd = "synthetic" + "-secret-pwd"
    fake_win_path = "C:\\Us" + "ers\\Alice\\shot.ghost-hands-capture.png"
    fake_linux_path = "/ho" + "me/bob/notes.txt"
    raw_rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="privacy.check",
        action_sequence=[
            {
                "action": "navigate",
                "params": {
                    "url": "https://example.local/login",
                    "api_key": fake_api_key,
                    "password": fake_pwd,
                    "screenshot_bytes": b"\x89PNG\r\n\x1a\nrawbytes",
                    "data_uri": "data:image/png;base64,iVBORw0KGgo=",
                    "note": f"saved to {fake_win_path} and {fake_linux_path}",
                },
                "succeeded": True,
            }
        ],
        dom_or_ax_anchors=[
            {
                "url_pattern": "https://example.local/login",
                "css_selector": "#submit",
                "screenshot": b"raw-img",
            }
        ],
        outcome_verified=True,
        inputs={"token": fake_pat},
    )
    persisted = append_ghost_hands_outcome_record(outcomes_path, raw_rec)
    raw_text = outcomes_path.read_text(encoding="utf-8")

    for forbidden in (
        fake_api_key,
        fake_pwd,
        fake_pat,
        "data:image/png",
        ".ghost-hands-capture.png",
        "Alice",
        "/ho" + "me/bob",
        "rawbytes",
    ):
        assert forbidden not in raw_text, f"Leaked forbidden substring: {forbidden!r}"

    verdict = validate_ghost_hands_trajectory_record(persisted)
    assert verdict["valid"] is True, verdict


def test_tier_b_and_bucket_a_excluded_from_autonomous_compilation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"

    for idx in range(2):
        append_ghost_hands_outcome_record(
            outcomes_path,
            build_ghost_hands_trajectory_record(
                surface="browser",
                workflow_name="sensitive.checkout",
                trajectory_id=f"tierb-{idx}",
                action_sequence=[{"action": "click", "params": {"url": "https://shop.local/pay"}, "succeeded": True}],
                dom_or_ax_anchors=[{"url_pattern": "https://shop.local/pay", "css_selector": "#pay"}],
                outcome_verified=True,
                tier="TIER_B_HUMAN_CONFIRM",
            ),
        )
    for idx in range(2):
        append_ghost_hands_outcome_record(
            outcomes_path,
            build_ghost_hands_trajectory_record(
                surface="desktop",
                workflow_name="bucket_a.private",
                trajectory_id=f"bucketa-{idx}",
                action_sequence=[{"action": "click", "params": {"target": "Vault"}, "succeeded": True}],
                dom_or_ax_anchors=[{"window_title_pattern": "Vault"}],
                outcome_verified=True,
                metadata={"bucket": "A"},
            ),
        )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0
    assert report.trajectories_quarantined >= 2


def test_ghost_hands_desktop_flow_emits_verified_trajectory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )

    def _desktop_backend(payload: dict[str, Any]) -> dict[str, Any]:
        return {"status": "ok", "action": payload.get("action", "click")}

    res = gh.desktop_do(
        "CalcFixtureWindow",
        [{"action": "click", "name": "EqualsButton"}],
        backend=_desktop_backend,
    )
    assert res["ok"] is True

    records = _read_jsonl(outcomes_path)
    assert len(records) == 1
    rec = records[0]
    assert rec["surface"] == "desktop"
    assert rec["outcome_verified"] is True
    assert validate_ghost_hands_trajectory_record(rec)["valid"] is True


def test_trace_validator_rejects_missing_fields_and_unredacted_privacy_leaks() -> None:
    bad_surface = {
        "trajectory_id": "t-1",
        "surface": "hologram",
        "action_sequence": [{"action": "click"}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(bad_surface)["valid"] is False

    empty_actions = {
        "trajectory_id": "t-2",
        "surface": "browser",
        "action_sequence": [],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(empty_actions)["valid"] is False

    fake_sk = "sk" + "-" + "abc123456789"
    leaked_key = {
        "trajectory_id": "t-3",
        "surface": "browser",
        "action_sequence": [{"action": "type", "params": {"val": fake_sk}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(leaked_key)["valid"] is False

    leaked_image = {
        "trajectory_id": "t-4",
        "surface": "browser",
        "action_sequence": [{"action": "capture", "params": {"img": "data:image/png;base64,AAA"}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(leaked_image)["valid"] is False

    leaked_home = {
        "trajectory_id": "t-5",
        "surface": "desktop",
        "action_sequence": [{"action": "open", "params": {"path": "C:\\Us" + "ers\\Alice\\secret.txt"}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(leaked_home)["valid"] is False


# ---------------------------------------------------------------------------
# Astra Regression Tests: 9 P1 + 3 P2 fixes
# ---------------------------------------------------------------------------


def test_p1_01_strict_bool_verification_rejects_non_bools_and_tracks_malformed(
    tmp_path: Path,
) -> None:
    """P1 #1: string 'false'/'true' and int 1 rejected for outcome_verified / verified."""
    for bad_val in ("false", "true", 1, 0, "1", None):
        rec = {
            "trajectory_id": f"strict-bool-{bad_val!r}",
            "surface": "browser",
            "action_sequence": [{"action": "click", "params": {}, "succeeded": True}],
            "dom_or_ax_anchors": [],
            "outcome_verified": bad_val,
        }
        assert validate_ghost_hands_trajectory_record(rec)["valid"] is False
        assert outcome_record_to_trajectory(rec) is None

        legacy_rec = {
            "record_id": f"legacy-bool-{bad_val!r}",
            "surface": "browser",
            "workflow_name": "legacy.bool",
            "steps": [{"action": "click", "params": {}, "succeeded": True}],
            "verified": bad_val,
        }
        assert outcome_record_to_trajectory(legacy_rec) is None

    # Failed outcomes never compile into verified playbooks.
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    for idx in range(2):
        append_ghost_hands_outcome_record(
            outcomes_path,
            build_ghost_hands_trajectory_record(
                surface="browser",
                workflow_name="failed.flow",
                trajectory_id=f"fail-{idx}",
                action_sequence=[{"action": "click", "params": {}, "succeeded": False}],
                dom_or_ax_anchors=[],
                outcome_verified=False,
            ),
        )
    # Also write raw malformed rows with non-bool outcome_verified.
    with outcomes_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "trajectory_id": "bad-str-bool",
                    "surface": "browser",
                    "action_sequence": [{"action": "click"}],
                    "dom_or_ax_anchors": [],
                    "outcome_verified": "true",
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "trajectory_id": "bad-int-bool",
                    "surface": "browser",
                    "action_sequence": [{"action": "click"}],
                    "dom_or_ax_anchors": [],
                    "outcome_verified": 1,
                }
            )
            + "\n"
        )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0
    assert daemon.status()["outcomes_malformed_count"] >= 2


def test_p1_02_legacy_steps_tier_b_quarantine(tmp_path: Path) -> None:
    """P1 #2: legacy steps records with Tier-B indicators are quarantined like action_sequence."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"

    legacy_records = [
        {
            "record_id": "leg-tier-b",
            "trajectory_id": "leg-tier-b",
            "surface": "browser",
            "workflow_name": "legacy.pay",
            "tier": "TIER_B_HUMAN_CONFIRM",
            "steps": [{"action": "click", "params": {"url": "https://shop.local/pay"}, "succeeded": True}],
            "verified": True,
        },
        {
            "record_id": "leg-bucket-a",
            "trajectory_id": "leg-bucket-a",
            "surface": "desktop",
            "workflow_name": "legacy.vault",
            "metadata": {"bucket": "A"},
            "steps": [{"action": "click", "params": {"target": "Vault"}, "succeeded": True}],
            "verified": True,
        },
        {
            "record_id": "leg-quarantined-meta",
            "trajectory_id": "leg-quarantined-meta",
            "surface": "browser",
            "workflow_name": "legacy.q",
            "metadata": {"tier_b_quarantined": True},
            "steps": [{"action": "click", "params": {"url": "https://shop.local/q"}, "succeeded": True}],
            "verified": True,
        },
    ]
    ops_dir.mkdir(parents=True, exist_ok=True)
    outcomes_path.write_text(
        "\n".join(json.dumps(r) for r in legacy_records) + "\n",
        encoding="utf-8",
    )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0
    assert report.new_outcomes_ingested == 0
    assert all(outcome_record_to_trajectory(r) is None for r in legacy_records)


def test_p1_03_ghost_hands_single_canonical_enriched_record(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #3: GhostHands browse_swarm emits ONE record preserving metadata.is_local_or_staging & anchors."""
    base_url, _port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _loopback_transport(tab: dict[str, Any]) -> dict[str, Any]:
        url = str(tab.get("url") or tab.get("target") or "")
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"status": "ok", "status_code": int(resp.status), "content": body}

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh_res = gh.browse_swarm(
        [f"{base_url}/flow-a"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=_loopback_transport,
    )
    assert gh_res["ok"] is True

    records = _read_jsonl(outcomes_path)
    assert len(records) == 1
    rec = records[0]
    tids = [r.get("trajectory_id") for r in records]
    assert len(tids) == len(set(tids))
    assert rec.get("metadata", {}).get("is_local_or_staging") is True
    assert isinstance(rec.get("dom_or_ax_anchors"), (list, dict))
    assert validate_ghost_hands_trajectory_record(rec)["valid"] is True


def test_p1_04_failed_recorder_write_leaves_cursor_and_id_uncommitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #4: OSError during record_trajectory keeps cursor before failed line and retries cleanly."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="retry.write",
        trajectory_id="retry-id-001",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )

    real_record = daemon.recorder.record_trajectory

    def _failing_record(*args: Any, **kwargs: Any) -> Any:
        raise OSError("simulated disk full")

    monkeypatch.setattr(daemon.recorder, "record_trajectory", _failing_record)
    daemon.run_distillation_cycle()

    st_fail = daemon.status()
    assert st_fail["ingested_trajectories"] == 0
    state_disk = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk.get("outcomes_cursor_offset", 0) == 0
    assert "retry-id-001" not in state_disk.get("seen_outcome_record_ids", [])

    # Next cycle succeeds once write stops failing.
    monkeypatch.setattr(daemon.recorder, "record_trajectory", real_record)
    report2 = daemon.run_distillation_cycle()
    assert report2.new_outcomes_ingested == 1
    assert report2.ingested_trajectories == 1
    state_disk_after = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk_after.get("outcomes_cursor_offset", 0) > 0


def test_p1_05_malformed_latency_row_isolated_valid_row_ingested(tmp_path: Path) -> None:
    """P1 #5: malformed row (latency_ms='N/A') is skipped and counted; next valid row ingests."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    bad_row = {
        "trajectory_id": "bad-latency-1",
        "surface": "browser",
        "action_sequence": [{"action": "click", "params": {}, "succeeded": True}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
        "latency_ms": "N/A",
    }
    good_row = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="valid.after.bad",
        trajectory_id="good-after-bad-1",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local"}],
        outcome_verified=True,
    )
    outcomes_path.write_text(
        json.dumps(bad_row) + "\n" + json.dumps(good_row) + "\n",
        encoding="utf-8",
    )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    report = daemon.run_distillation_cycle()
    assert report.new_outcomes_ingested == 1
    assert report.ingested_trajectories == 1
    assert daemon.status()["outcomes_malformed_count"] >= 1


def test_p1_06_browser_escalation_not_certified_verified(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #6: BrowserExecutor result with metadata.requires_tier2=True does not log outcome_verified=True."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _SpaShellTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><body><div id='root'></div></body></html>",
                "metadata": {"requires_tier2": True, "reason": "empty_spa_shell"},
            }

        async def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><body><div id='root'></div></body></html>",
                "metadata": {"requires_tier2": True, "reason": "empty_spa_shell"},
            }

    async def _run() -> Any:
        grant = SignedLoopbackGrant.mint("127.0.0.1", port)
        executor = BrowserExecutor(
            transport=_SpaShellTransport(loopback_grant=grant),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
        )
        try:
            return await executor.execute_task(
                BrowserTask(
                    url=f"{base_url}/spa",
                    action="extract",
                    selector="#root",
                    context={"is_local_or_staging": True},
                )
            )
        finally:
            await executor.close()

    res = asyncio.run(_run())
    assert res.status == TAB_STATUS_COMPLETED

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_p1_07_browser_text_entry_actions_excluded(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #7: BrowserExecutor fill/type actions (case-insensitive) are excluded and task.value never logged."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    secret_val = "SuperPrivateFormInput98765"

    class _OkTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"status": TAB_STATUS_COMPLETED, "status_code": 200, "content": "ok"}

    async def _run() -> None:
        for action in ("fill", "FILL", "type", "Type"):
            grant = SignedLoopbackGrant.mint("127.0.0.1", port)
            executor = BrowserExecutor(
                transport=_OkTransport(loopback_grant=grant),
                config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
            )
            try:
                await executor.execute_task(
                    BrowserTask(
                        url=f"{base_url}/form",
                        action=action,
                        selector="#input",
                        value=secret_val,
                        context={"is_local_or_staging": True},
                    )
                )
            finally:
                await executor.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert records == []
    if outcomes_path.exists():
        assert secret_val not in outcomes_path.read_text(encoding="utf-8")


def test_p1_08_preparation_only_backends_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #8: preparation-only dispatch (local_dispatch / cdp_manager) emits outcome_verified=False."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    # Simulate optional live CUL backend modules being unavailable at the import boundary.
    real_import_module = importlib.import_module
    unavailable_backends = frozenset(
        {
            "fractalpus.ghost_hands.browser_farm_v2",
            "fractalpus.ghost_hands.web_swarm",
            "fractalpus.ghost_hands.real_browser_bridge",
            "fractalpus.ghost_hands.desktop_matrix",
        }
    )

    def _import_without_live_backends(name: str, package: str | None = None) -> Any:
        if name in unavailable_backends:
            raise ImportError(f"backend unavailable in test: {name}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _import_without_live_backends)
    gh.hybrid_dispatcher = None
    gh.cdp_manager = None
    gh.desktop_matrix = None
    gh.native_bridge = None

    gh.browse_swarm(
        ["http://127.0.0.1:12345/prep"],
        action="browse",
        context={"is_local_or_staging": True},
    )

    gh.desktop_do(
        "PrepWindow",
        [{"action": "click", "name": "OkButton"}],
    )

    records = _read_jsonl(outcomes_path)
    assert len(records) >= 1
    assert all(r.get("outcome_verified") is not True for r in records), f"Unexpected records: {records}"
    traj_records = [r for r in records if "action_sequence" in r]
    assert len(traj_records) == 2, f"Expected browser+desktop local_dispatch trajectories, got: {records}"
    assert all(r.get("outcome_verified") is False for r in traj_records), f"Unexpected traj records: {traj_records}"


def test_p1_09_numeric_and_scalar_sensitive_fields_redacted_and_rejected(
    tmp_path: Path,
) -> None:
    """P1 #9: redact_sensitive_payload redacts int/float/bool/str/bytes; validator rejects unredacted."""
    payload = {
        "cvv": 123,
        "pin": 4321,
        "ssn": 123456789,
        "card_number": 4111222233334444,
        "password": "secret-password",
        "token": b"raw-token-bytes",
        "secret": True,
        "api_key": 3.14159,
    }
    redacted = redact_sensitive_payload(payload)
    for k in payload:
        assert redacted[k] == "<REDACTED>", f"Key {k!r} was not redacted: {redacted[k]!r}"

    # Validator rejects unredacted numeric/scalar sensitive fields.
    for key, val in (
        ("cvv", 123),
        ("pin", 4321),
        ("ssn", 123456789),
        ("card_number", 4111222233334444),
        ("secret", True),
        ("api_key", 3.14),
        ("token", b"raw-tok"),
    ):
        bad_rec = {
            "trajectory_id": f"unred-{key}",
            "surface": "browser",
            "action_sequence": [{"action": "click", "params": {key: val}}],
            "dom_or_ax_anchors": [],
            "outcome_verified": True,
        }
        verdict = validate_ghost_hands_trajectory_record(bad_rec)
        assert verdict["valid"] is False, f"Validator failed to reject {key}={val!r}"

    # Serialized JSONL output via append_ghost_hands_outcome_record must not leak values.
    outcomes_path = tmp_path / ".ops" / "ghost_hands_outcomes.jsonl"
    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="redact.scalars",
        trajectory_id="redact-scalars-1",
        action_sequence=[{"action": "click", "params": dict(payload), "succeeded": True}],
        dom_or_ax_anchors=[],
        outcome_verified=True,
    )
    persisted = append_ghost_hands_outcome_record(outcomes_path, rec)
    raw_text = outcomes_path.read_text(encoding="utf-8")
    for leak in ("4321", "123456789", "4111222233334444", "secret-password", "raw-token-bytes", "3.14159"):
        assert leak not in raw_text, f"Leaked scalar sensitive value: {leak!r}"
    assert validate_ghost_hands_trajectory_record(persisted)["valid"] is True


def test_p2_10_partial_jsonl_write_not_skipped(tmp_path: Path) -> None:
    """P2 #10: partial line without trailing newline is not skipped; ingested once completed."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec1 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="partial.flow",
        trajectory_id="partial-1",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/1"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/1"}],
        outcome_verified=True,
    )
    rec2 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="partial.flow",
        trajectory_id="partial-2",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/2"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/2"}],
        outcome_verified=True,
    )
    line1 = json.dumps(rec1) + "\n"
    line2 = json.dumps(rec2)
    split_at = len(line2) // 2

    outcomes_path.write_bytes((line1 + line2[:split_at]).encode("utf-8"))

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    r1 = daemon.run_distillation_cycle()
    assert r1.new_outcomes_ingested == 1
    assert r1.ingested_trajectories == 1
    state_disk = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk["outcomes_cursor_offset"] == len(line1.encode("utf-8"))

    with outcomes_path.open("ab") as fh:
        fh.write((line2[split_at:] + "\n").encode("utf-8"))

    r2 = daemon.run_distillation_cycle()
    assert r2.new_outcomes_ingested == 1
    assert r2.ingested_trajectories == 2


def test_p2_11_same_second_executions_have_distinct_ids_and_explicit_id_retained(
    tmp_path: Path,
) -> None:
    """P2 #11: independent same-second calls generate distinct cul-<16 hex> IDs; explicit ID kept."""
    r1 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="dup.check",
        action_sequence=[{"action": "click", "params": {}, "succeeded": True}],
        dom_or_ax_anchors=[],
        outcome_verified=True,
    )
    r2 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="dup.check",
        action_sequence=[{"action": "click", "params": {}, "succeeded": True}],
        dom_or_ax_anchors=[],
        outcome_verified=True,
    )
    id1, id2 = r1["trajectory_id"], r2["trajectory_id"]
    assert id1 != id2
    assert id1.startswith("ghost_hands-") and len(id1) == 28
    assert id2.startswith("cul-") and len(id2) == 20

    outcomes_path = tmp_path / ".ops" / "ghost_hands_outcomes.jsonl"
    explicit = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="dup.check",
        trajectory_id="explicit-retry-id",
        action_sequence=[{"action": "click", "params": {}, "succeeded": True}],
        dom_or_ax_anchors=[],
        outcome_verified=True,
    )
    persisted = append_ghost_hands_outcome_record(outcomes_path, explicit)
    assert persisted["trajectory_id"] == "explicit-retry-id"


def test_p2_12_fully_paused_ghost_hands_emits_no_invalid_v1_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #12: fully paused Tier-B GhostHands writes only a receipt dict, no invalid v1 trajectory."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    res = gh.browse_swarm(
        ["https://stripe.com/pay/checkout"],
        action="purchase",
        context={"tier_b_reason": "payment"},
    )
    assert res["executed_count"] == 0
    assert res.get("backend_used") == "policy_paused"

    records = _read_jsonl(outcomes_path)
    for rec in records:
        assert "action_sequence" not in rec

    # Validator still rejects empty action_sequence v1 records.
    empty_v1 = {
        "trajectory_id": "empty-v1",
        "surface": "browser",
        "action_sequence": [],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_ghost_hands_trajectory_record(empty_v1)["valid"] is False


# ---------------------------------------------------------------------------
# Astra Round-2 Regression Tests (P1 #1 - #7, P2 #8 - #11)
# ---------------------------------------------------------------------------


def test_r2_p1_01_browse_swarm_paused_handoff_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P1 #1: WebSwarmReport with paused_handoff_count=1 yields 0 executed, 1 paused, no verified record."""
    from dataclasses import dataclass, field
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    @dataclass
    class _FakeWebSwarmReport:
        paused_handoff_count: int = 1
        results: list[Any] = field(default_factory=lambda: [SimpleNamespace(status="HUMAN_HANDOFF_REQUIRED")])

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )

    res = gh.browse_swarm(
        ["http://127.0.0.1:12345/handoff"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=lambda _tab: _FakeWebSwarmReport(),
    )
    assert res["executed_count"] == 0
    assert res["paused_tier_b_count"] == 1

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r2_p1_02_computer_do_abstained_backend_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P1 #2: Desktop backend returning ok=False/dispatched=False/abstained=True yields ok False & 0 executed."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _AbstainedDesktop:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(ok=False, dispatched=False, abstained=True, reason="blocked")

        def execute(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(ok=False, dispatched=False, abstained=True, reason="blocked")

        def run(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(ok=False, dispatched=False, abstained=True, reason="blocked")

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    backend = _AbstainedDesktop()

    res = gh.computer_do(
        "BlockedWindow",
        [{"action": "click", "name": "Submit"}],
        backend=backend,
    )
    assert backend.calls >= 1
    assert res["ok"] is False
    assert res["executed_count"] == 0

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r2_p1_03_string_false_succeeded_rejected_and_zero_playbooks(tmp_path: Path) -> None:
    """R2 P1 #3: action_sequence with succeeded='false' fails validation and produces 0 playbooks."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    records = []
    for i in range(3):
        rec = {
            "schema": "cul_trajectory.v1",
            "trajectory_id": f"r2-str-false-{i}",
            "surface": "browser",
            "workflow_name": "browser.str_false",
            "action_sequence": [{"action": "navigate", "succeeded": "false"}],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local"}],
            "outcome_verified": True,
        }
        assert validate_ghost_hands_trajectory_record(rec)["valid"] is False
        records.append(rec)

    outcomes_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0


def test_r2_p1_04_nested_tier_b_and_bucket_a_quarantined(tmp_path: Path) -> None:
    """R2 P1 #4: nested metadata.nested.tier='TIER_B' and step metadata.ctx.bucket='A' are quarantined."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="nested.tierb.flow",
        trajectory_id="r2-nested-tierb-1",
        action_sequence=[
            {
                "action": "click",
                "params": {"url": "https://example.local/pay"},
                "metadata": {"ctx": {"bucket": "A"}},
                "succeeded": True,
            }
        ],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/pay"}],
        outcome_verified=True,
        metadata={"nested": {"tier": "TIER_B"}},
    )
    append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0


def test_r2_p1_05_concurrent_distillation_no_duplicate_support(tmp_path: Path) -> None:
    """R2 P1 #5: Two concurrent threads calling run_distillation_cycle() on 1 record yield support <= 1."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="concurrent.dedup",
        trajectory_id="r2-concurrent-001",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/c"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/c"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            daemon.run_distillation_cycle()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []

    trajectories = daemon.recorder.load_trajectories()
    assert len(trajectories) == 1
    assert daemon.status()["ingested_trajectories"] <= 1


def test_r2_p1_06_malformed_legacy_steps_does_not_stall_ingestion(tmp_path: Path) -> None:
    """R2 P1 #6: Legacy record with steps=[{'action': 'bogus'}] increments malformed count and does not stall."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    bad_legacy = {
        "trajectory_id": "r2-bad-legacy-1",
        "surface": "browser",
        "steps": [{"action": "bogus"}],
        "verified": True,
    }
    good_rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="valid.after.legacy",
        trajectory_id="r2-good-after-legacy-1",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/ok"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/ok"}],
        outcome_verified=True,
    )
    outcomes_path.write_text(
        json.dumps(bad_legacy) + "\n" + json.dumps(good_rec) + "\n",
        encoding="utf-8",
    )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    report = daemon.run_distillation_cycle()
    assert daemon.status()["outcomes_malformed_count"] >= 1
    assert report.new_outcomes_ingested == 1
    assert report.ingested_trajectories == 1


def test_r2_p1_07_title_pin_redacted_in_payload_and_browser_executor(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P1 #7: redact_sensitive_payload and BrowserExecutor never persist '123456' from title 'PIN: 123456'."""
    redacted = redact_sensitive_payload({"title": "PIN: 123456"})
    assert "123456" not in json.dumps(redacted)

    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _PinTitleTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><head><title>PIN: 123456</title></head><body>ok</body></html>",
            }

        async def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><head><title>PIN: 123456</title></head><body>ok</body></html>",
            }

    async def _run() -> None:
        grant = SignedLoopbackGrant.mint("127.0.0.1", port)
        executor = BrowserExecutor(
            transport=_PinTitleTransport(loopback_grant=grant),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
        )
        try:
            await executor.execute_task(
                BrowserTask(
                    url=f"{base_url}/pin-page",
                    action="browse",
                    context={"is_local_or_staging": True},
                )
            )
        finally:
            await executor.close()

    asyncio.run(_run())
    if outcomes_path.exists():
        raw_text = outcomes_path.read_text(encoding="utf-8")
        assert "123456" not in raw_text


def test_r2_p2_08_browse_swarm_returns_matching_trajectory_id(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P2 #8: Normal GhostHands.browse_swarm returns trajectory_id matching ghost_hands_outcomes.jsonl."""
    base_url, _port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _loopback_transport(tab: dict[str, Any]) -> dict[str, Any]:
        url = str(tab.get("url") or tab.get("target") or "")
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"status": "ok", "status_code": int(resp.status), "content": body}

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    res = gh.browse_swarm(
        [f"{base_url}/flow-a"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=_loopback_transport,
    )
    assert res["ok"] is True
    tid = res.get("trajectory_id")
    assert tid is not None

    records = _read_jsonl(outcomes_path)
    assert len(records) == 1
    assert records[0].get("trajectory_id") == tid


def test_r2_p2_09_computer_do_preserves_desktop_anchor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P2 #9: Desktop GhostHands.computer_do preserves window_title_pattern on ingested trajectories."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh.computer_do(
        "MyAnchorWindow",
        [{"action": "click", "name": "OkButton"}],
        backend=lambda _spec: SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok"),
    )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    daemon.run_distillation_cycle()
    trajectories = daemon.recorder.load_trajectories()
    assert len(trajectories) >= 1
    assert any(
        step.desktop_anchor is not None and step.desktop_anchor.window_title_pattern == "MyAnchorWindow"
        for traj in trajectories
        for step in traj.steps
    )


def test_r2_p2_10_same_length_file_replacement_resets_cursor(tmp_path: Path) -> None:
    """R2 P2 #10: Replacing ghost_hands_outcomes.jsonl with same-byte-length file containing new id ingests it."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec1 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="replace.flow",
        trajectory_id="same-len-id-0001",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/a"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/a"}],
        outcome_verified=True,
    )
    rec2 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="replace.flow",
        trajectory_id="same-len-id-0002",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/a"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/a"}],
        outcome_verified=True,
    )
    line1 = (json.dumps(rec1) + "\n").encode("utf-8")
    line2 = (json.dumps(rec2) + "\n").encode("utf-8")
    assert len(line1) == len(line2)

    outcomes_path.write_bytes(line1)
    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    r1 = daemon.run_distillation_cycle()
    assert r1.new_outcomes_ingested == 1

    outcomes_path.write_bytes(line2)
    r2 = daemon.run_distillation_cycle()
    assert r2.new_outcomes_ingested == 1
    assert r2.ingested_trajectories == 2


def test_r2_p2_11_validator_rejects_nested_list_and_dict_secrets() -> None:
    """R2 P2 #11: validate_ghost_hands_trajectory_record rejects password: ['plain value'] and pin: {'value': 1234}."""
    for params in ({"password": ["plain value"]}, {"pin": {"value": 1234}}):
        bad_rec = {
            "trajectory_id": "r2-nested-secret",
            "surface": "browser",
            "action_sequence": [{"action": "click", "params": params}],
            "dom_or_ax_anchors": [],
            "outcome_verified": True,
        }
        verdict = validate_ghost_hands_trajectory_record(bad_rec)
        assert verdict["valid"] is False, f"Validator failed to reject nested secret: {params!r}"


def test_r3_p1_01_browser_executor_preserves_quarantine_markers(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #1: BrowserExecutor preserves bucket/tier_b_quarantined markers and does not certify Tier-A verified."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    async def _run() -> None:
        grant_a = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_a = BrowserExecutor(
            transport=LoopbackHttpTransport(loopback_grant=grant_a),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_a),
        )
        grant_b = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_b = BrowserExecutor(
            transport=LoopbackHttpTransport(loopback_grant=grant_b),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_b),
        )
        try:
            await ex_a.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-a",
                    action="extract",
                    context={"is_local_or_staging": True, "bucket": "A"},
                )
            )
            await ex_b.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-b",
                    action="extract",
                    context={"is_local_or_staging": True, "tier_b_quarantined": True},
                )
            )
        finally:
            await ex_a.close()
            await ex_b.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 2
    for rec in records:
        meta = rec.get("metadata") or {}
        assert meta.get("tier_b_quarantined") is True
        assert rec.get("outcome_verified") is False
        assert rec.get("tier") != "TIER_A_AUTONOMOUS"


def test_r3_p1_02_build_record_preserves_step_level_quarantine_markers() -> None:
    """R3 P1 #2: build_ghost_hands_trajectory_record preserves step-level quarantine markers and propagates quarantine."""
    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="r3.step.quarantine",
        trajectory_id="r3-step-q-1",
        action_sequence=[
            {
                "action": "click",
                "params": {"url": "https://example.local/checkout"},
                "bucket": "A",
                "tier_b_quarantined": True,
                "requires_human_handoff": True,
                "tier": "TIER_B_HUMAN_CONFIRM",
                "succeeded": True,
            }
        ],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/checkout"}],
        outcome_verified=True,
    )
    step_meta = rec["action_sequence"][0].get("metadata") or {}
    assert step_meta.get("bucket") == "A"
    assert step_meta.get("tier_b_quarantined") is True
    assert step_meta.get("requires_human_handoff") is True
    assert step_meta.get("tier") == "TIER_B_HUMAN_CONFIRM"
    rec_meta = rec.get("metadata") or {}
    assert rec_meta.get("tier_b_quarantined") is True or rec.get("tier") == "TIER_B_HUMAN_CONFIRM"


def test_r3_p1_03_build_record_rejects_string_false_outcome_verified() -> None:
    """R3 P1 #3: build_ghost_hands_trajectory_record(..., outcome_verified='false') raises ValueError."""
    with pytest.raises(ValueError, match="outcome_verified"):
        build_ghost_hands_trajectory_record(
            surface="browser",
            workflow_name="r3.strict.bool",
            trajectory_id="r3-strict-bool-1",
            action_sequence=[{"action": "click", "params": {"url": "https://example.local"}, "succeeded": True}],
            dom_or_ax_anchors=[{"url_pattern": "https://example.local"}],
            outcome_verified="false",  # type: ignore[arg-type]
        )


def test_r3_p1_04_legacy_contradictory_verified_rejected() -> None:
    """R3 P1 #4: outcome_record_to_trajectory rejects legacy record with verified=True and outcome_verified=False."""
    contradictory = {
        "trajectory_id": "r3-contradictory-1",
        "surface": "browser",
        "steps": [{"action": "click", "url": "https://example.local/a"}],
        "verified": True,
        "outcome_verified": False,
    }
    assert outcome_record_to_trajectory(contradictory) is None


def test_r3_p1_05_computer_do_vision_pyramid_without_backend_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #5: computer_do with vision_pyramid grounding and backend=None does not certify executed/verified."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    res = gh.computer_do(
        "CalcWindow",
        [{"action": "click", "name": "EqualsButton", "grounding": "vision_pyramid"}],
        backend=None,
    )
    assert res["executed_count"] == 0
    assert res.get("outcome_verified") is not True

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r3_p1_06_computer_do_none_or_paused_backend_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #6: computer_do backend returning None or paused_tier_b is neither executed nor verified."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )

    res_none = gh.computer_do(
        "NullWindow",
        [{"action": "click", "name": "OkButton"}],
        backend=lambda _spec: None,
    )
    assert res_none["executed_count"] == 0
    assert res_none.get("ok") is False

    res_paused = gh.computer_do(
        "PausedWindow",
        [{"action": "click", "name": "PayButton"}],
        backend=lambda _spec: {"status": "paused_tier_b", "requires_human_handoff": True},
    )
    assert res_paused["executed_count"] == 0
    assert res_paused.get("ok") is False

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r3_p1_07_browse_swarm_dry_run_and_nested_failure_not_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #7: browse_swarm dry_run/undispatched or nested failure is not executed/verified."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )

    res_dry = gh.browse_swarm(
        ["http://127.0.0.1:12345/dry"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=lambda _tab: {"ok": True, "dry_run": True, "dispatched": False},
    )
    assert res_dry["executed_count"] == 0

    res_nested = gh.browse_swarm(
        ["http://127.0.0.1:12345/nested-fail"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=lambda _tab: {
            "ok": True,
            "failed_count": 1,
            "results": [{"status": "failed", "error": "timeout"}],
        },
    )
    assert res_nested["executed_count"] == 0

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r3_p1_08_computer_do_distinct_uia_anchors_for_different_buttons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #8: computer_do clicking EqualsButton vs ClearButton produces distinct dom_or_ax_anchors."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    def ok_backend(_spec: Any) -> Any:
        return SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok")

    gh.computer_do(
        "Calculator",
        [{"action": "click", "name": "EqualsButton", "uia_automation_id": "equalButton", "uia_control_type": "Button"}],
        backend=ok_backend,
    )
    gh.computer_do(
        "Calculator",
        [{"action": "click", "name": "ClearButton", "uia_automation_id": "clearButton", "uia_control_type": "Button"}],
        backend=ok_backend,
    )

    records = _read_jsonl(outcomes_path)
    assert len(records) == 2
    anchors_eq = records[0].get("dom_or_ax_anchors") or []
    anchors_cl = records[1].get("dom_or_ax_anchors") or []
    assert anchors_eq != anchors_cl
    assert any(
        any(a.get(k) for k in ("uia_name", "uia_automation_id", "uia_control_type", "target"))
        for a in anchors_eq
    )
    assert any(
        any(a.get(k) for k in ("uia_name", "uia_automation_id", "uia_control_type", "target"))
        for a in anchors_cl
    )


def test_r3_p1_09_two_daemon_instances_concurrent_no_duplicate_append(tmp_path: Path) -> None:
    """R3 P1 #9: Two distinct CerebellumDistillerDaemon instances sharing state_dir/outcomes_log_path do not duplicate-append."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="r3.two.daemons",
        trajectory_id="r3-two-daemons-001",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/two"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/two"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon_a = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    daemon_b = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _run_daemon(d: CerebellumDistillerDaemon) -> None:
        try:
            barrier.wait(timeout=5.0)
            d.run_distillation_cycle()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run_daemon, args=(daemon_a,))
    t2 = threading.Thread(target=_run_daemon, args=(daemon_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []

    trajectories = daemon_a.recorder.load_trajectories()
    matching = [t for t in trajectories if t.trajectory_id == "r3-two-daemons-001"]
    assert len(matching) == 1


def test_r3_p1_10_browser_executor_click_requires_postcondition(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P1 #10: BrowserExecutor click without postcondition emits outcome_verified=False; with postcondition emits True."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _ClickNoPostconditionTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "action_executed": True,
                "postcondition_verified": False,
                "url_changed": False,
                "dom_changed": False,
            }

    class _ClickWithPostconditionTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "action_executed": True,
                "postcondition_verified": True,
                "url_changed": True,
                "dom_changed": True,
            }

    async def _run() -> None:
        grant_no = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_no = BrowserExecutor(
            transport=_ClickNoPostconditionTransport(loopback_grant=grant_no),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_no),
        )
        grant_yes = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_yes = BrowserExecutor(
            transport=_ClickWithPostconditionTransport(loopback_grant=grant_yes),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_yes),
        )
        try:
            await ex_no.execute_task(
                BrowserTask(
                    url=f"{base_url}/click-no-post",
                    action="click",
                    context={"is_local_or_staging": True, "selector": "#btn"},
                )
            )
            await ex_yes.execute_task(
                BrowserTask(
                    url=f"{base_url}/click-with-post",
                    action="click",
                    context={"is_local_or_staging": True, "selector": "#btn"},
                )
            )
        finally:
            await ex_no.close()
            await ex_yes.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 2
    assert records[0].get("outcome_verified") is False
    assert records[1].get("outcome_verified") is True


def test_r3_p2_11_unsupported_action_verb_rejected() -> None:
    """R3 P2 #11: outcome_record_to_trajectory rejects unsupported action verb 'hover' instead of mapping to assert_dom."""
    rec = {
        "schema": "cul_trajectory.v1",
        "trajectory_id": "r3-unsupported-verb-1",
        "surface": "browser",
        "workflow_name": "browser.hover",
        "action_sequence": [{"action": "hover", "params": {"selector": "#menu"}, "succeeded": True}],
        "dom_or_ax_anchors": [{"url_pattern": "https://example.local"}],
        "outcome_verified": True,
    }
    assert outcome_record_to_trajectory(rec) is None


def test_r3_p2_12_browse_swarm_invalid_handoff_count_does_not_abort_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 P2 #12: browse_swarm with handoff_count='unknown' on one tab does not raise or abort healthy siblings."""
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _mixed_transport(tab: dict[str, Any]) -> dict[str, Any]:
        url = str(tab.get("url") or tab.get("target") or "")
        if "bad-handoff" in url:
            return {"status": "ok", "status_code": 200, "handoff_count": "unknown"}
        return {"status": "ok", "status_code": 200, "content": "<html><body>healthy</body></html>"}

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    res = gh.browse_swarm(
        ["http://127.0.0.1:12345/bad-handoff", "http://127.0.0.1:12345/healthy"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=_mixed_transport,
    )
    assert isinstance(res, dict)
    assert res["executed_count"] >= 1


# ---------------------------------------------------------------------------
# Astra Round-4 Regression Tests (1 - 12)
# ---------------------------------------------------------------------------


def test_r4_01_browser_transport_quarantine_markers_from_metadata_and_context(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #1: Quarantine markers preserved from both transport result.metadata and task context."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _QuarantineMetaTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><body>ok</body></html>",
                "metadata": {
                    "tier": "TIER_B_HUMAN_CONFIRM",
                    "bucket": "A",
                    "requires_human_handoff": True,
                    "tier_b_quarantined": True,
                },
            }

        async def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return await self.action(*args, **kwargs)

    async def _run() -> None:
        grant_m = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_m = BrowserExecutor(
            transport=_QuarantineMetaTransport(loopback_grant=grant_m),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_m),
        )
        grant_c = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex_c = BrowserExecutor(
            transport=LoopbackHttpTransport(loopback_grant=grant_c),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant_c),
        )
        try:
            await ex_m.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-a",
                    action="extract",
                    context={"is_local_or_staging": True},
                )
            )
            await ex_c.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-b",
                    action="extract",
                    context={
                        "is_local_or_staging": True,
                        "tier": "TIER_B_HUMAN_CONFIRM",
                        "bucket": "A",
                        "requires_human_handoff": True,
                        "tier_b_quarantined": True,
                    },
                )
            )
        finally:
            await ex_m.close()
            await ex_c.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 2
    for rec in records:
        meta = rec.get("metadata") or {}
        assert meta.get("tier_b_quarantined") is True
        assert meta.get("requires_human_handoff") is True
        assert meta.get("bucket") == "A"
        assert rec.get("outcome_verified") is False


def test_r4_02_ghost_hands_preserves_quarantine_context_browser_and_desktop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #2: GhostHands preserves explicit quarantine context on browser and desktop recording paths."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    q_ctx = {
        "is_local_or_staging": True,
        "bucket": "A",
        "tier": "TIER_B_HUMAN_CONFIRM",
        "requires_human_handoff": True,
        "tier_b_quarantined": True,
    }
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh.browse_swarm(
        ["http://127.0.0.1:12345/q-browser"],
        action="browse",
        context=dict(q_ctx),
        transport=lambda _tab: {"status": "ok", "status_code": 200, "content": "<html><body>ok</body></html>"},
    )
    gh.computer_do(
        "QWindow",
        [{"action": "click", "name": "OkButton"}],
        context=dict(q_ctx),
        backend=lambda _spec: SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok"),
    )

    records = _read_jsonl(outcomes_path)
    traj_records = [r for r in records if "action_sequence" in r]
    assert len(traj_records) == 2
    for rec in traj_records:
        meta = rec.get("metadata") or {}
        assert meta.get("bucket") == "A"
        assert meta.get("tier_b_quarantined") is True
        assert meta.get("requires_human_handoff") is True
        assert rec.get("outcome_verified") is False


def test_r4_03_browser_click_zero_completed_steps_not_verified(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #3: Browser click with steps=() emits no verified click trajectory."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _EmptyStepsTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "steps": (),
            }

    async def _run() -> None:
        grant = SignedLoopbackGrant.mint("127.0.0.1", port)
        executor = BrowserExecutor(
            transport=_EmptyStepsTransport(loopback_grant=grant),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
        )
        try:
            await executor.execute_task(
                BrowserTask(
                    url=f"{base_url}/empty-steps",
                    action="click",
                    context={"is_local_or_staging": True, "selector": "#btn"},
                )
            )
        finally:
            await executor.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r4_04_missing_or_error_browser_receipts_not_executed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #4: Missing/error browser receipts (None, {'error': 'timeout'}, {}) are not executed/verified."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    for bad_receipt in (None, {"error": "timeout"}, {}):
        res = gh.browse_swarm(
            ["http://127.0.0.1:12345/bad-receipt"],
            action="browse",
            context={"is_local_or_staging": True},
            transport=lambda _tab, r=bad_receipt: r,
        )
        assert res["executed_count"] == 0, f"Unexpected executed_count for {bad_receipt!r}: {res}"

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r4_05_desktop_dispatch_rejects_failure_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #5: Desktop dispatch rejects False, 'error', arbitrary failure strings, and evidence-less objects."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    for bad_result in (False, "error", "arbitrary failure string", SimpleNamespace(reason="no_evidence")):
        res = gh.computer_do(
            "FailWindow",
            [{"action": "click", "name": "OkButton"}],
            backend=lambda _spec, r=bad_result: r,
        )
        assert res["ok"] is False, f"Expected ok=False for {bad_result!r}: {res}"
        assert res["executed_count"] == 0, f"Expected executed_count=0 for {bad_result!r}: {res}"

    records = _read_jsonl(outcomes_path)
    assert all(r.get("outcome_verified") is not True for r in records)


def test_r4_06_desktop_anchor_identity_preserved_across_distillation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #6: Separate Equals and Clear clicks preserve anchor identity and never collapse into one cluster."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )

    def ok_backend(_spec: Any) -> Any:
        return SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok")

    for _ in range(2):
        gh.computer_do(
            "Calculator",
            [
                {
                    "action": "click",
                    "name": "Equals",
                    "control_type": "Button",
                    "automation_id": "equalButton",
                    "target": "Equals",
                }
            ],
            backend=ok_backend,
        )
        gh.computer_do(
            "Calculator",
            [
                {
                    "action": "click",
                    "name": "Clear",
                    "control_type": "Button",
                    "automation_id": "clearButton",
                    "target": "Clear",
                }
            ],
            backend=ok_backend,
        )

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    daemon.run_distillation_cycle()
    trajectories = daemon.recorder.load_trajectories()
    assert len(trajectories) == 4
    anchors = [
        (
            step.desktop_anchor.uia_name,
            step.desktop_anchor.uia_control_type,
            step.desktop_anchor.uia_automation_id,
        )
        for traj in trajectories
        for step in traj.steps
        if step.desktop_anchor is not None
    ]
    assert any(a[0] == "Equals" or a[2] == "equalButton" for a in anchors)
    assert any(a[0] == "Clear" or a[2] == "clearButton" for a in anchors)
    assert daemon.store.count() >= 2


def test_r4_07_browser_click_negative_evidence_forces_unverified(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #7: Negative click evidence forces outcome_verified=False even with dom_changed=True."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    cases = [
        {"disabled": True},
        {"action_executed": False},
        {"postcondition_verified": False},
        {"clicked": False},
    ]

    async def _run() -> None:
        for idx, extra in enumerate(cases):
            class _NegTransport(LoopbackHttpTransport):
                _extra = extra

                async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                    payload = {
                        "status": TAB_STATUS_COMPLETED,
                        "status_code": 200,
                        "dom_changed": True,
                    }
                    payload.update(self._extra)
                    return payload

            grant = SignedLoopbackGrant.mint("127.0.0.1", port)
            executor = BrowserExecutor(
                transport=_NegTransport(loopback_grant=grant),
                config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
            )
            try:
                await executor.execute_task(
                    BrowserTask(
                        url=f"{base_url}/neg-{idx}",
                        action="click",
                        context={"is_local_or_staging": True, "selector": "#btn"},
                    )
                )
            finally:
                await executor.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == len(cases)
    for rec in records:
        assert rec.get("outcome_verified") is False


def test_r4_08_sensitive_redacted_flag_and_payload_preserved(tmp_path: Path) -> None:
    """R4 #8: sensitive_redacted=True preserved on steps and params/outputs redacted before persistence."""
    outcomes_path = tmp_path / ".ops" / "ghost_hands_outcomes.jsonl"
    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="r4.sensitive.flag",
        trajectory_id="r4-sensitive-1",
        action_sequence=[
            {
                "action": "click",
                "params": {"password": "super-secret-value"},
                "outputs": {"token": "tok-secret-value"},
                "sensitive_redacted": True,
                "succeeded": True,
            }
        ],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/login"}],
        outcome_verified=True,
    )
    persisted = append_ghost_hands_outcome_record(outcomes_path, rec)
    raw = outcomes_path.read_text(encoding="utf-8")
    assert "super-secret-value" not in raw
    assert "tok-secret-value" not in raw
    assert persisted["action_sequence"][0].get("sensitive_redacted") is True

    traj = outcome_record_to_trajectory(persisted)
    assert traj is not None
    assert traj.steps[0].sensitive_redacted is True


def test_r4_09_daemon_recognizes_tier_b_quarantined_without_metadata(tmp_path: Path) -> None:
    """R4 #9: Daemon recognizes tier='TIER_B_QUARANTINED' and lowercase variant without companion metadata."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    for idx, tier_val in enumerate(("TIER_B_QUARANTINED", "tier_b_quarantined")):
        rec = {
            "schema": "cul_trajectory.v1",
            "trajectory_id": f"r4-tierb-{idx}",
            "surface": "browser",
            "workflow_name": f"r4.tierb.{idx}",
            "tier": tier_val,
            "action_sequence": [{"action": "click", "params": {"url": "https://example.local/q"}, "succeeded": True}],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local/q"}],
            "outcome_verified": True,
        }
        append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0


def test_r4_10_contradictory_verification_flags_rejected() -> None:
    """R4 #10: Contradictory verified/outcome_verified combinations rejected in validator and daemon."""
    cases = [
        {"verified": False, "outcome_verified": True},
        {"verified": True, "outcome_verified": False},
    ]
    for idx, flags in enumerate(cases):
        rec = {
            "schema": "cul_trajectory.v1",
            "trajectory_id": f"r4-contra-{idx}",
            "surface": "browser",
            "workflow_name": "r4.contra",
            "action_sequence": [{"action": "click", "params": {"url": "https://example.local/c"}, "succeeded": True}],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local/c"}],
            **flags,
        }
        assert validate_ghost_hands_trajectory_record(rec)["valid"] is False
        assert outcome_record_to_trajectory(rec) is None


def test_r4_11_concurrent_daemons_monotonic_cursor_and_counts(tmp_path: Path) -> None:
    """R4 #11: Concurrent daemons merge monotonic cursor offset and ingested counts in daemon_state.json."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec1 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="r4.mono",
        trajectory_id="r4-mono-1",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/1"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/1"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec1)

    daemon_a = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    daemon_b = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    daemon_a.run_distillation_cycle()

    rec2 = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="r4.mono",
        trajectory_id="r4-mono-2",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/2"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/2"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec2)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _run_d(d: CerebellumDistillerDaemon) -> None:
        try:
            barrier.wait(timeout=5.0)
            d.run_distillation_cycle()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run_d, args=(daemon_a,))
    t2 = threading.Thread(target=_run_d, args=(daemon_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []

    state_disk = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_disk["outcomes_cursor_offset"] == outcomes_path.stat().st_size
    assert state_disk["ingested_trajectories"] == 2


def test_r4_12_browser_extract_does_not_copy_unobserved_selector_anchor(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #12: Browser extract does not copy requested selector into dom_or_ax_anchors unless observed."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    async def _run() -> None:
        grant = SignedLoopbackGrant.mint("127.0.0.1", port)
        executor = BrowserExecutor(
            transport=LoopbackHttpTransport(loopback_grant=grant),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
        )
        try:
            await executor.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-a",
                    action="extract",
                    context={"is_local_or_staging": True, "selector": "#missing-sel"},
                )
            )
        finally:
            await executor.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 1
    anchors = records[0].get("dom_or_ax_anchors") or []
    assert all(a.get("selector") != "#missing-sel" for a in anchors)
    assert all(a.get("css_selector") != "#missing-sel" for a in anchors)


def test_p1_01_desktop_bucket_a_quarantine_direct_and_outcomes_and_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1: Desktop Bucket A quarantine preserved on direct recorder & .ops/ghost_hands_outcomes.jsonl and never distilled."""
    from types import SimpleNamespace

    from fractalpus.ghost_hands.cerebellum_daemon import LiveTrajectoryRecorder

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    direct_dir = ops_dir / "direct_recorder"
    cerebellum_dir = ops_dir / "cerebellum"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    recorder = LiveTrajectoryRecorder(state_dir=direct_dir, repo_root=tmp_path)
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
        trajectory_recorder=recorder,
    )
    gh.computer_do(
        "BucketAWindow",
        [{"action": "click", "name": "ConfirmPayment"}],
        context={"is_local_or_staging": True, "bucket": "A"},
        backend=lambda _spec: SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok"),
    )

    recorded = _read_jsonl(recorder.log_path)
    assert len(recorded) == 1
    rec_meta = recorded[0].get("metadata") or {}
    assert rec_meta.get("bucket") == "A"
    assert recorded[0].get("outcome_verified") is not True

    outcomes = [r for r in _read_jsonl(outcomes_path) if "action_sequence" in r]
    assert len(outcomes) == 1
    out_meta = outcomes[0].get("metadata") or {}
    assert out_meta.get("bucket") == "A"
    assert outcomes[0].get("outcome_verified") is False

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0


def test_p1_02_per_action_and_per_tab_quarantine_override_permissive_base_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2: Per-action/per-tab quarantine markers override permissive base_context."""
    from types import SimpleNamespace

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    permissive_ctx = {
        "is_local_or_staging": True,
        "bucket": "B",
        "tier": "TIER_A_AUTO",
        "tier_b_quarantined": False,
        "requires_human_handoff": False,
    }
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh.computer_do(
        "OverrideWindow",
        [
            {
                "action": "click",
                "name": "DangerBtn",
                "bucket": "A",
                "tier_b_quarantined": True,
                "requires_human_handoff": True,
                "tier": "TIER_B_HUMAN_CONFIRM",
            }
        ],
        context=dict(permissive_ctx),
        backend=lambda _spec: SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok"),
    )
    gh.browse_swarm(
        ["http://127.0.0.1:12345/override-tab"],
        action="browse",
        context=dict(permissive_ctx),
        transport=lambda _tab: {
            "status": "ok",
            "status_code": 200,
            "content": "<html><body>ok</body></html>",
            "bucket": "A",
            "tier_b_quarantined": True,
            "requires_human_handoff": True,
            "tier": "TIER_B_HUMAN_CONFIRM",
        },
    )

    records = [r for r in _read_jsonl(outcomes_path) if "action_sequence" in r]
    assert len(records) >= 1
    for rec in records:
        meta = rec.get("metadata") or {}
        assert meta.get("bucket") == "A"
        assert meta.get("tier_b_quarantined") is True
        assert meta.get("requires_human_handoff") is True
        assert meta.get("tier") == "TIER_B_HUMAN_CONFIRM"
        assert rec.get("outcome_verified") is False


def test_p1_03_desktop_sensitive_redacted_redacts_uia_fields_both_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #3: Desktop action with sensitive_redacted=True redacts UIA fields and preserves flag on both paths."""
    from types import SimpleNamespace

    from fractalpus.ghost_hands.cerebellum_daemon import LiveTrajectoryRecorder

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    direct_dir = ops_dir / "direct_recorder"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    recorder = LiveTrajectoryRecorder(state_dir=direct_dir, repo_root=tmp_path)
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
        trajectory_recorder=recorder,
    )
    secrets = ("secret-uia-name", "secret-uia-label", "secret-target", "secret-text", "secret-val")
    gh.computer_do(
        "SensitiveWindow",
        [
            {
                "action": "type",
                "name": secrets[0],
                "uia_name": secrets[1],
                "target": secrets[2],
                "text": secrets[3],
                "value": secrets[4],
                "sensitive_redacted": True,
            }
        ],
        context={"is_local_or_staging": True},
        backend=lambda _spec: SimpleNamespace(ok=True, dispatched=True, abstained=False, reason="ok"),
    )

    recorded = _read_jsonl(recorder.log_path)
    assert len(recorded) == 1
    outcomes = [r for r in _read_jsonl(outcomes_path) if "action_sequence" in r]
    assert len(outcomes) == 1

    for rec in (recorded[0], outcomes[0]):
        dumped = json.dumps(rec)
        for secret in secrets:
            assert secret not in dumped
        steps = rec.get("action_sequence") or rec.get("steps") or []
        assert len(steps) >= 1
        assert steps[0].get("sensitive_redacted") is True


def test_p1_04_webswarm_click_zero_steps_dry_run_not_dispatched_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #4: WebSwarm click with steps_completed=0 / nested / dry_run=True / dispatched=False is unverified."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    responses = {
        "http://127.0.0.1:12345/p1-zero": {"status": "ok", "status_code": 200, "steps_completed": 0},
        "http://127.0.0.1:12345/p1-nested": {"status": "ok", "status_code": 200, "metadata": {"steps_completed": 0}},
        "http://127.0.0.1:12345/p1-dry": {"status": "ok", "status_code": 200, "dry_run": True},
        "http://127.0.0.1:12345/p1-nodisp": {"status": "ok", "status_code": 200, "dispatched": False},
    }
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/ghost_hands_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "ghost_hands_kill_switch"),
    )
    gh.browse_swarm(
        list(responses.keys()),
        action="click",
        context={"is_local_or_staging": True},
        transport=lambda tab: responses[tab.url],
    )

    records = [r for r in _read_jsonl(outcomes_path) if "action_sequence" in r]
    assert all(r.get("outcome_verified") is False for r in records)


def test_p1_05_browser_executor_rejects_dry_run_undispatched_and_zero_steps(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #5: BrowserExecutor rejects dry_run=True, dispatched=False, and click with steps_completed=0."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _FlagTransport(LoopbackHttpTransport):
        def __init__(self, payload: dict[str, Any], **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._payload = payload

        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return dict(self._payload)

        async def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return dict(self._payload)

    cases = [
        ("extract", {"status": TAB_STATUS_COMPLETED, "status_code": 200, "content": "ok", "dry_run": True}, "dry_run", True),
        ("extract", {"status": TAB_STATUS_COMPLETED, "status_code": 200, "content": "ok", "dispatched": False}, "dispatched", False),
        ("click", {"status": TAB_STATUS_COMPLETED, "status_code": 200, "steps_completed": 0}, "steps_completed", 0),
    ]

    async def _run() -> None:
        for idx, (action_name, payload, _key, _val) in enumerate(cases):
            grant = SignedLoopbackGrant.mint("127.0.0.1", port)
            ex = BrowserExecutor(
                transport=_FlagTransport(payload, loopback_grant=grant),
                config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
            )
            try:
                await ex.execute_task(
                    BrowserTask(
                        url=f"{base_url}/p1-05-{idx}",
                        action=action_name,
                        context={"is_local_or_staging": True, "selector": "#btn"},
                    )
                )
            finally:
                await ex.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 3
    for rec, (_action, _payload, key, val) in zip(records, cases, strict=True):
        assert rec.get("outcome_verified") is False
        assert (rec.get("metadata") or {}).get(key) == val


def test_p1_06_browser_executor_merges_restrictive_nested_metadata_quarantine(
    loopback_server: tuple[str, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #6: BrowserExecutor merges restrictive nested payload['metadata'] quarantine markers over permissive defaults."""
    base_url, port = loopback_server
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    class _NestedQuarantineTransport(LoopbackHttpTransport):
        async def action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": TAB_STATUS_COMPLETED,
                "status_code": 200,
                "content": "<html><body>ok</body></html>",
                "bucket": "B",
                "tier": "TIER_A_AUTO",
                "tier_b_quarantined": False,
                "requires_human_handoff": False,
                "metadata": {
                    "bucket": "A",
                    "tier_b_quarantined": True,
                    "requires_human_handoff": True,
                    "tier": "TIER_B_HUMAN_CONFIRM",
                },
            }

        async def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return await self.action(*args, **kwargs)

    async def _run() -> None:
        grant = SignedLoopbackGrant.mint("127.0.0.1", port)
        ex = BrowserExecutor(
            transport=_NestedQuarantineTransport(loopback_grant=grant),
            config=BrowserExecutorConfig(ops_dir=ops_dir, allow_loopback=True, loopback_grant=grant),
        )
        try:
            await ex.execute_task(
                BrowserTask(
                    url=f"{base_url}/flow-a",
                    action="extract",
                    context={"is_local_or_staging": True},
                )
            )
        finally:
            await ex.close()

    asyncio.run(_run())
    records = _read_jsonl(outcomes_path)
    assert len(records) == 1
    meta = records[0].get("metadata") or {}
    assert meta.get("bucket") == "A"
    assert meta.get("tier_b_quarantined") is True
    assert meta.get("requires_human_handoff") is True
    assert meta.get("tier") == "TIER_B_HUMAN_CONFIRM"
    assert records[0].get("outcome_verified") is False


def test_p1_07_daemon_same_inode_truncation_resets_cursor(tmp_path: Path) -> None:
    """P1 #7: Same-inode truncation (truncate-to-0 and truncate-and-rewrite) resets daemon cursor."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    def _make_rec(tid: str) -> dict[str, Any]:
        return build_ghost_hands_trajectory_record(
            surface="browser",
            workflow_name="p1.trunc",
            trajectory_id=tid,
            action_sequence=[{"action": "click", "params": {"url": f"https://example.local/{tid}"}, "succeeded": True}],
            dom_or_ax_anchors=[{"url_pattern": f"https://example.local/{tid}"}],
            outcome_verified=True,
        )

    append_ghost_hands_outcome_record(outcomes_path, _make_rec("p1-trunc-1"))
    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    daemon.run_distillation_cycle()
    orig_inode = outcomes_path.stat().st_ino

    # Truncate-to-0 in place (preserving inode).
    with outcomes_path.open("r+", encoding="utf-8") as fh:
        fh.truncate(0)
    daemon.run_distillation_cycle()
    state_after_zero = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_after_zero["outcomes_cursor_offset"] == 0

    # Truncate-and-rewrite shorter record in place (preserving inode).
    shorter = json.dumps(_make_rec("p1-trunc-2")) + "\n"
    with outcomes_path.open("r+", encoding="utf-8") as fh:
        fh.truncate(0)
        fh.seek(0)
        fh.write(shorter)
    assert outcomes_path.stat().st_ino == orig_inode
    daemon.run_distillation_cycle()
    state_after_rewrite = json.loads((cerebellum_dir / DAEMON_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_after_rewrite["ingested_trajectories"] >= 2
    assert state_after_rewrite["outcomes_cursor_offset"] == outcomes_path.stat().st_size


def test_p1_08_concurrent_distillation_cycles_no_deadlock(tmp_path: Path) -> None:
    """P1 #8: Concurrent run_distillation_cycle calls complete without deadlock."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    for idx in range(3):
        rec = build_ghost_hands_trajectory_record(
            surface="browser",
            workflow_name="p1.concurrent",
            trajectory_id=f"p1-conc-{idx}",
            action_sequence=[{"action": "click", "params": {"url": f"https://example.local/{idx}"}, "succeeded": True}],
            dom_or_ax_anchors=[{"url_pattern": f"https://example.local/{idx}"}],
            outcome_verified=True,
        )
        append_ghost_hands_outcome_record(outcomes_path, rec)

    daemons = [
        CerebellumDistillerDaemon(
            state_dir=cerebellum_dir,
            repo_root=tmp_path,
            outcomes_log_path=outcomes_path,
            min_support=2,
        )
        for _ in range(3)
    ]
    barrier = threading.Barrier(len(daemons))
    errors: list[BaseException] = []

    def _run(d: CerebellumDistillerDaemon) -> None:
        try:
            barrier.wait(timeout=3.0)
            d.run_distillation_cycle()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_run, args=(d,)) for d in daemons]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive(), "Concurrent distillation cycle deadlocked"
    assert errors == []


def test_p1_09_recorder_oserror_aborts_ingestion_without_advancing_cursor(tmp_path: Path) -> None:
    """P1 #9: OSError/read failure during ingestion aborts cleanly without advancing cursor or duplicating support."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="p1.oserror",
        trajectory_id="p1-oserr-1",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/oserr"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/oserr"}],
        outcome_verified=True,
    )
    append_ghost_hands_outcome_record(outcomes_path, rec)

    class _FailingRecorder:
        def load_trajectories(self, *, raise_on_error: bool = False) -> list[Any]:
            if raise_on_error:
                raise OSError("simulated disk read failure")
            return []

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=1,
    )
    daemon.recorder = _FailingRecorder()  # type: ignore[assignment]
    daemon.run_distillation_cycle()

    state_path = cerebellum_dir / DAEMON_STATE_FILENAME
    if state_path.is_file():
        state_disk = json.loads(state_path.read_text(encoding="utf-8"))
        assert state_disk.get("outcomes_cursor_offset", 0) == 0


def test_p1_10_structured_otp_fields_rejected_and_redacted() -> None:
    """P1 #10: Structured OTP fields (otp, totp, passcode, verification_code) are rejected and redacted."""
    for field in ("otp", "totp", "passcode", "verification_code"):
        redacted = redact_sensitive_payload({field: "123456", "safe": "ok"})
        assert "123456" not in json.dumps(redacted)
        assert redacted.get("safe") == "ok"

        rec = {
            "schema": "cul_trajectory.v1",
            "trajectory_id": f"p1-otp-{field}",
            "surface": "browser",
            "workflow_name": "p1.otp",
            "action_sequence": [{"action": "type", "params": {field: "123456"}, "succeeded": True}],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local/login"}],
            "outcome_verified": True,
        }
        res = validate_ghost_hands_trajectory_record(rec)
        assert res["valid"] is False


def test_p1_11_dry_run_and_failed_steps_rejected_and_unverified() -> None:
    """P1 #11: dry_run=True, provenance='dry_run', succeeded=False, and outputs={'ok': False} are rejected/unverified."""
    bad_cases = [
        {"dry_run": True, "outcome_verified": True},
        {"provenance": "dry_run", "outcome_verified": True},
        {
            "action_sequence": [{"action": "click", "params": {"url": "https://example.local/f"}, "succeeded": False}],
            "outcome_verified": True,
        },
        {
            "action_sequence": [
                {"action": "click", "params": {"url": "https://example.local/f"}, "succeeded": True, "outputs": {"ok": False}}
            ],
            "outcome_verified": True,
        },
    ]
    for idx, overrides in enumerate(bad_cases):
        rec: dict[str, Any] = {
            "schema": "cul_trajectory.v1",
            "trajectory_id": f"p1-bad-{idx}",
            "surface": "browser",
            "workflow_name": "p1.bad",
            "action_sequence": [{"action": "click", "params": {"url": "https://example.local/ok"}, "succeeded": True}],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local/ok"}],
        }
        rec.update(overrides)
        assert validate_ghost_hands_trajectory_record(rec)["valid"] is False
        traj = outcome_record_to_trajectory(rec)
        assert traj is None or traj.outcome_verified is False


def test_p1_cure_01_sensitive_url_query_and_fragment_params_scrubbed_and_rejected(tmp_path: Path) -> None:
    """Cure P1 #1: Sensitive URL query & fragment params are redacted and rejected if unredacted."""
    dirty_url = "https://example.local/auth?verification_code=123456&passcode=987654&safe=ok#access_token=tok999&sid=sess888"
    redacted = redact_sensitive_payload({"url": dirty_url})
    dumped = json.dumps(redacted)
    for secret in ("123456", "987654", "tok999", "sess888"):
        assert secret not in dumped
    assert "safe=ok" in dumped

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="cure.url.redact",
        trajectory_id="cure-p1-01-built",
        action_sequence=[{"action": "navigate", "params": {"url": dirty_url}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": dirty_url}],
        outcome_verified=True,
    )
    rec_dump = json.dumps(rec)
    for secret in ("123456", "987654", "tok999", "sess888"):
        assert secret not in rec_dump
    assert validate_ghost_hands_trajectory_record(rec)["valid"] is True

    raw_unredacted = {
        "schema_version": "cul_trajectory.v1",
        "trajectory_id": "cure-p1-01-raw",
        "surface": "browser",
        "workflow_name": "cure.url.raw",
        "action_sequence": [{"action": "navigate", "params": {"url": dirty_url}, "succeeded": True}],
        "dom_or_ax_anchors": [{"url_pattern": dirty_url}],
        "outcome_verified": True,
    }
    res = validate_ghost_hands_trajectory_record(raw_unredacted)
    assert res["valid"] is False
    assert any("unredacted_sensitive_url_param" in e for e in res["errors"])


def test_p1_cure_02_sensitive_redacted_step_scrubs_dom_or_ax_anchors() -> None:
    """Cure P1 #2: sensitive_redacted=True steps never retain private desktop/DOM anchors."""
    rec = build_ghost_hands_trajectory_record(
        surface="desktop",
        workflow_name="cure.sensitive.anchor",
        trajectory_id="cure-p1-02-anchor",
        action_sequence=[
            {
                "action": "type",
                "params": {"text": "secret-val"},
                "sensitive_redacted": True,
                "succeeded": True,
            }
        ],
        dom_or_ax_anchors=[{"uia_name": "Private Label", "window_title": "Vault"}],
        outcome_verified=True,
    )
    assert "Private Label" not in json.dumps(rec)
    assert "Vault" not in json.dumps(rec)

    raw_rec = {
        "schema_version": "cul_trajectory.v1",
        "trajectory_id": "cure-p1-02-raw",
        "surface": "desktop",
        "workflow_name": "cure.sensitive.anchor.raw",
        "action_sequence": [
            {
                "action": "click",
                "params": {},
                "sensitive_redacted": True,
                "succeeded": True,
            }
        ],
        "dom_or_ax_anchors": [{"uia_name": "Private Label"}],
        "outcome_verified": True,
    }
    traj = outcome_record_to_trajectory(raw_rec)
    assert traj is not None
    assert "Private Label" not in json.dumps(traj.to_dict())


def test_p1_cure_03_nested_restrictive_metadata_overrides_permissive_outer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cure P1 #3: Nested requires_tier2=True and tier='BLOCKED' override permissive outer fields."""
    from fractalpus.ghost_hands import browser_executor as be_mod
    from fractalpus.ghost_hands.browser_executor import BrowserExecutor, BrowserExecutorConfig, BrowserTask

    monkeypatch.setattr(
        be_mod,
        "validate_headless_browse_url",
        lambda url, **kwargs: (url, "example.local", 443, "https"),
    )

    class _NestedRestrictiveTransport:
        name = "nested_restrictive"

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        async def fetch(self, url: str, *, headers: Any = None, timeout_seconds: float = 30.0) -> dict[str, Any]:
            return dict(self._payload, url=url)

        async def action(self, url: str, *, action: str, selector: str | None = None, value: str | None = None, timeout_seconds: float = 30.0) -> dict[str, Any]:
            return dict(self._payload, url=url)

        async def close(self) -> None:
            return None

    ops1 = tmp_path / "ops1"
    exec1 = BrowserExecutor(
        transport=_NestedRestrictiveTransport(
            {
                "status_code": 200,
                "headers": {},
                "body": "<html><body>OK</body></html>",
                "requires_tier2": False,
                "metadata": {"requires_tier2": True},
            }
        ),
        config=BrowserExecutorConfig(ops_dir=ops1),
    )
    res1 = asyncio.run(exec1.execute_task(BrowserTask(url="https://example.local/t2", action="extract")))
    assert res1.metadata.get("requires_tier2") is True
    outcomes1 = ops1 / "ghost_hands_outcomes.jsonl"
    assert not outcomes1.exists()

    ops2 = tmp_path / "ops2"
    exec2 = BrowserExecutor(
        transport=_NestedRestrictiveTransport(
            {
                "status_code": 200,
                "headers": {},
                "body": "<html><body>OK</body></html>",
                "tier": "TIER_A_AUTONOMOUS",
                "metadata": {"tier": "BLOCKED"},
            }
        ),
        config=BrowserExecutorConfig(ops_dir=ops2),
    )
    res2 = asyncio.run(exec2.execute_task(BrowserTask(url="https://example.local/blk", action="extract")))
    assert res2.metadata.get("tier") == "BLOCKED"
    outcomes2 = ops2 / "ghost_hands_outcomes.jsonl"
    if outcomes2.exists():
        rows = [json.loads(line) for line in outcomes2.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert all(r.get("outcome_verified") is False for r in rows)


def test_p1_cure_04_dom_save_failed_not_marked_postcondition_verified() -> None:
    """Cure P1 #4: Clicking Save that mutates DOM to 'Save failed' sets postcondition_verified=False."""
    from fractalpus.ghost_hands.browser_executor import CDPLiveTransport

    class _FakeTab:
        session_id = "tab-1"

    class _FakeChannel:
        async def create_tab(self, url: str = "about:blank", timeout: float = 30.0) -> Any:
            return _FakeTab()

        async def navigate(self, session_id: str, url: str, timeout: float = 30.0) -> dict[str, Any]:
            return {"status": 200}

        async def evaluate(self, session_id: str, expression: str, return_by_value: bool = True, timeout: float = 30.0) -> Any:
            if "el.click()" in expression:
                return {
                    "found": True,
                    "disabled": False,
                    "clicked": True,
                    "pre_url": "https://example.local/form",
                    "post_url": "https://example.local/form",
                    "pre_snap": "10:Form ready:",
                    "post_snap": "22:Form ready Save failed:",
                    "pre_text": "Form ready",
                    "post_text": "Form ready Save failed",
                    "aria_invalid": False,
                    "alert_text": "Save failed",
                }
            return {"title": "Form", "html": "<html><body>Form ready Save failed</body></html>", "url": "https://example.local/form"}

        async def close_tab(self, session_id: str) -> None:
            return None

    transport = CDPLiveTransport()
    transport._channel = _FakeChannel()  # type: ignore[assignment]
    res = asyncio.run(transport.action("https://example.local/form", action="click", selector="#save"))
    assert res["dom_changed"] is True
    assert res["error_detected"] is True
    assert res["postcondition_verified"] is False


def test_p1_cure_05_step_outputs_dry_run_undispatched_rejected_and_unverified(tmp_path: Path) -> None:
    """Cure P1 #5: Step outputs={'dry_run': True, 'dispatched': False} fails validation and cannot compile."""
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    for i in range(2):
        rec = {
            "schema_version": "cul_trajectory.v1",
            "trajectory_id": f"cure-p1-05-dry-{i}",
            "surface": "browser",
            "workflow_name": "cure.dryrun.step",
            "action_sequence": [
                {
                    "action": "click",
                    "params": {"url": "https://example.local/submit"},
                    "outputs": {"dry_run": True, "dispatched": False},
                    "succeeded": True,
                }
            ],
            "dom_or_ax_anchors": [{"url_pattern": "https://example.local/submit"}],
            "outcome_verified": True,
        }
        assert validate_ghost_hands_trajectory_record(rec)["valid"] is False
        traj = outcome_record_to_trajectory(rec)
        assert traj is None or traj.verified is False
        append_ghost_hands_outcome_record(outcomes_path, rec)

    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0


def test_p1_cure_06_os_file_lock_no_stale_theft_and_dedup_support(tmp_path: Path) -> None:
    """Cure P1 #6: Live OS file lock cannot be stolen by stale_sec=0, and duplicate trajectory_ids never yield support 2."""
    from fractalpus.ghost_hands.cerebellum_daemon import _file_lock

    lock_file = tmp_path / ".test.lock"
    with _file_lock(lock_file, timeout_sec=1.0, stale_sec=0.0):
        with pytest.raises(TimeoutError):
            with _file_lock(lock_file, timeout_sec=0.15, stale_sec=0.0):
                pass

    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"
    ops_dir.mkdir(parents=True, exist_ok=True)

    rec = build_ghost_hands_trajectory_record(
        surface="browser",
        workflow_name="cure.dedup.support",
        trajectory_id="cure-p1-06-dup-id",
        action_sequence=[{"action": "click", "params": {"url": "https://example.local/x"}, "succeeded": True}],
        dom_or_ax_anchors=[{"url_pattern": "https://example.local/x"}],
        outcome_verified=True,
    )
    daemon = CerebellumDistillerDaemon(
        state_dir=cerebellum_dir,
        repo_root=tmp_path,
        outcomes_log_path=outcomes_path,
        min_support=2,
    )
    traj = outcome_record_to_trajectory(rec)
    assert traj is not None
    # Force duplicate appends of the exact same trajectory_id into the recorder
    daemon.recorder.record_trajectory(traj)
    daemon.recorder.record_trajectory(traj)
    report = daemon.run_distillation_cycle()
    assert report.playbooks_compiled == []
    assert daemon.store.count() == 0
