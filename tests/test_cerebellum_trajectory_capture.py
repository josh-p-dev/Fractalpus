"""Behavioral delta gate tests for live CUL trajectory capture -> Cerebellum distillation."""

from __future__ import annotations

import asyncio
import http.server
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.browser_executor import (
    TAB_STATUS_COMPLETED,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
    LoopbackHttpTransport,
)
from fractalpus.cul.cerebellum_daemon import (
    DAEMON_STATE_FILENAME,
    CerebellumDistillerDaemon,
    append_cul_outcome_record,
    build_cul_trajectory_record,
)
from fractalpus.cul.ghost_hands import GhostHands, GhostHandsConfig
from fractalpus.cul.tier_policy import SignedLoopbackGrant, TierPolicy
from fractalpus.cul.trace_validator import validate_cul_trajectory_record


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
    outcomes_path = ops_dir / "cul_outcomes.jsonl"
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
            outcomes_log_path=".ops/cul_outcomes.jsonl",
        ),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "cul_kill_switch"),
    )
    gh_res = gh.browse_swarm(
        [f"{base_url}/flow-c"],
        action="browse",
        context={"is_local_or_staging": True},
        transport=_loopback_transport,
    )
    assert gh_res["ok"] is True
    assert gh_res["executed_count"] == 1

    # 3. Verify 3 validated trajectory records landed in .ops/cul_outcomes.jsonl with zero leaks.
    records = _read_jsonl(outcomes_path)
    assert len(records) == 3
    for rec in records:
        verdict = validate_cul_trajectory_record(rec)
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
    outcomes_path = tmp_path / ".ops" / "cul_outcomes.jsonl"
    fake_api_key = "sk" + "-" + "syntheticKey123456"
    fake_pat = "ghp" + "_" + "syntheticTok1234567890"
    fake_pwd = "synthetic" + "-secret-pwd"
    fake_win_path = "C:\\Us" + "ers\\Alice\\shot.cul-capture.png"
    fake_linux_path = "/ho" + "me/bob/notes.txt"
    raw_rec = build_cul_trajectory_record(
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
    persisted = append_cul_outcome_record(outcomes_path, raw_rec)
    raw_text = outcomes_path.read_text(encoding="utf-8")

    for forbidden in (
        fake_api_key,
        fake_pwd,
        fake_pat,
        "data:image/png",
        ".cul-capture.png",
        "Alice",
        "/ho" + "me/bob",
        "rawbytes",
    ):
        assert forbidden not in raw_text, f"Leaked forbidden substring: {forbidden!r}"

    verdict = validate_cul_trajectory_record(persisted)
    assert verdict["valid"] is True, verdict


def test_tier_b_and_bucket_a_excluded_from_autonomous_compilation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    outcomes_path = ops_dir / "cul_outcomes.jsonl"
    cerebellum_dir = ops_dir / "cerebellum"

    for idx in range(2):
        append_cul_outcome_record(
            outcomes_path,
            build_cul_trajectory_record(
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
        append_cul_outcome_record(
            outcomes_path,
            build_cul_trajectory_record(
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
    outcomes_path = ops_dir / "cul_outcomes.jsonl"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, outcomes_log_path=".ops/cul_outcomes.jsonl"),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ops_dir / "cul_kill_switch"),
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
    assert validate_cul_trajectory_record(rec)["valid"] is True


def test_trace_validator_rejects_missing_fields_and_unredacted_privacy_leaks() -> None:
    bad_surface = {
        "trajectory_id": "t-1",
        "surface": "hologram",
        "action_sequence": [{"action": "click"}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_cul_trajectory_record(bad_surface)["valid"] is False

    empty_actions = {
        "trajectory_id": "t-2",
        "surface": "browser",
        "action_sequence": [],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_cul_trajectory_record(empty_actions)["valid"] is False

    fake_sk = "sk" + "-" + "abc123456789"
    leaked_key = {
        "trajectory_id": "t-3",
        "surface": "browser",
        "action_sequence": [{"action": "type", "params": {"val": fake_sk}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_cul_trajectory_record(leaked_key)["valid"] is False

    leaked_image = {
        "trajectory_id": "t-4",
        "surface": "browser",
        "action_sequence": [{"action": "capture", "params": {"img": "data:image/png;base64,AAA"}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_cul_trajectory_record(leaked_image)["valid"] is False

    leaked_home = {
        "trajectory_id": "t-5",
        "surface": "desktop",
        "action_sequence": [{"action": "open", "params": {"path": "C:\\Us" + "ers\\Alice\\secret.txt"}}],
        "dom_or_ax_anchors": [],
        "outcome_verified": True,
    }
    assert validate_cul_trajectory_record(leaked_home)["valid"] is False
