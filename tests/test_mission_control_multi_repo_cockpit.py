"""Tests for the Multi-Repo Swarm Cockpit Aggregator (#5755)."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

from fractalpus.autopilot.multi_repo_hub import enroll_repo
from fractalpus.mission_control import (
    MULTI_REPO_COCKPIT_SCHEMA_VERSION,
    collect_multi_repo_cockpit,
    create_cockpit_server,
    render_multi_repo_cockpit_json,
    render_multi_repo_cockpit_plain,
)

_UUID_PATTERN = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _build_healthy_repo(root: Path, shift_uuid: str) -> None:
    ops = root / ".ops"
    _write_json(
        ops / "autopilot_daemon.json",
        {
            "status": "healthy",
            "tick_count": 42,
            "tick_latency_ms": 18.5,
            "active_waves": 2,
            "open_prs": 3,
            "queued_prs": 1,
            "last_errors": [],
        },
    )
    _write_json(
        ops / "shifts" / "lead.json",
        {
            "conversation_id": shift_uuid,
            "level": "L1",
            "role": "builder",
            "title": "Primary wave lead",
            "status": "running",
        },
    )


def _build_degraded_repo(root: Path, shift_uuid: str) -> None:
    ops = root / ".ops"
    _write_json(
        ops / "autopilot_daemon.json",
        {
            "status": "degraded",
            "tick_count": 7,
            "tick_latency_ms": 120.0,
            "active_waves": 1,
            "open_prs": 1,
            "queued_prs": 2,
            "degraded_organs": {
                "merge_train": f"stalled waiting on cid={shift_uuid}",
            },
            "last_errors": [f"timeout while polling {shift_uuid}"],
        },
    )
    _write_json(
        ops / "shifts" / "broken.json",
        {
            "conversation_id": shift_uuid,
            "level": "L2",
            "role": "coordinator",
            "title": "Stuck lane",
            "status": "active",
        },
    )


def test_explicit_multi_workspace_aggregation_and_partial_failures(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha-service"
    beta = tmp_path / "beta-worker"
    uninit = tmp_path / "gamma-fresh"
    corrupt = tmp_path / "delta-corrupt"
    offline = tmp_path / "epsilon-offline"

    uuid_a = "11111111-2222-3333-4444-555555555555"
    uuid_b = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    _build_healthy_repo(alpha, uuid_a)
    _build_degraded_repo(beta, uuid_b)
    uninit.mkdir(parents=True)
    corrupt_ops = corrupt / ".ops"
    corrupt_ops.mkdir(parents=True)
    (corrupt_ops / "autopilot_daemon.json").write_text("{not-valid-json", encoding="utf-8")

    # Duplicate entry should be deduplicated cleanly.
    snapshot = collect_multi_repo_cockpit([alpha, beta, uninit, corrupt, offline, alpha])

    assert snapshot["discovery_source"] == "explicit"
    totals = snapshot["totals"]
    assert totals["enrolled_repos"] == 5
    assert totals["healthy_repos"] == 2  # alpha + uninit
    assert totals["degraded_repos"] == 3  # beta + corrupt + offline
    assert totals["active_waves"] == 3
    assert totals["active_shifts"] == 2
    assert totals["open_prs"] == 4
    assert totals["queued_prs"] == 3
    assert totals["degraded_organ_alerts"] >= 4

    by_name = {repo["repo_name"]: repo for repo in snapshot["repos"]}
    assert by_name["alpha-service"]["status"] == "healthy"
    assert by_name["gamma-fresh"]["ops_initialized"] is False
    assert by_name["gamma-fresh"]["status"] == "healthy"
    assert by_name["delta-corrupt"]["status"] == "degraded"
    assert by_name["epsilon-offline"]["exists"] is False
    assert by_name["epsilon-offline"]["status"] == "degraded"


def test_hub_registry_discovery_and_json_determinism(tmp_path: Path) -> None:
    hub_state = tmp_path / "hub" / "autopilot_hub.json"
    repo_one = tmp_path / "hub-repo-one"
    repo_two = tmp_path / "hub-repo-two"
    _build_healthy_repo(repo_one, "12345678-1234-1234-1234-1234567890ab")
    _build_degraded_repo(repo_two, "87654321-4321-4321-4321-ba0987654321")

    enroll_repo(repo_one, state_path=hub_state)
    enroll_repo(repo_two, state_path=hub_state)

    snapshot = collect_multi_repo_cockpit(hub_state_path=hub_state)
    assert snapshot["discovery_source"] == "autopilot_hub"
    assert snapshot["totals"]["enrolled_repos"] == 2
    assert snapshot["totals"]["healthy_repos"] == 1
    assert snapshot["totals"]["degraded_repos"] == 1

    rendered_a = render_multi_repo_cockpit_json(snapshot)
    rendered_b = render_multi_repo_cockpit_json(snapshot)
    assert rendered_a == rendered_b
    parsed = json.loads(rendered_a)
    assert parsed["totals"] == snapshot["totals"]
    assert len(parsed["repos"]) == 2


def test_plain_english_rendering_hides_uuid_soup_by_default_and_opts_in(tmp_path: Path) -> None:
    repo = tmp_path / "fleet-app"
    shift_uuid = "deadbeef-1234-5678-9abc-def012345678"
    _build_degraded_repo(repo, shift_uuid)

    snapshot = collect_multi_repo_cockpit([repo])

    default_view = render_multi_repo_cockpit_plain(snapshot)
    assert "Multi-Repo Swarm Cockpit" in default_view
    assert "fleet-app" in default_view
    assert "DEGRADED" in default_view
    assert "merge_train" in default_view
    assert _UUID_PATTERN.search(default_view) is None
    assert "cid=" not in default_view.lower()

    ids_view = render_multi_repo_cockpit_plain(snapshot, include_ids=True)
    assert shift_uuid in ids_view
    assert "shift_ids:" in ids_view

    verbose_view = render_multi_repo_cockpit_plain(snapshot, verbose=True)
    assert shift_uuid in verbose_view
    assert "path:" in verbose_view
    assert "ops_initialized:" in verbose_view


def test_empty_hub_returns_clean_zero_totals(tmp_path: Path) -> None:
    empty_hub = tmp_path / "empty_hub.json"
    snapshot = collect_multi_repo_cockpit(hub_state_path=empty_hub)
    assert snapshot["totals"]["enrolled_repos"] == 0
    assert snapshot["totals"]["healthy_repos"] == 0
    assert snapshot["totals"]["degraded_repos"] == 0
    plain = render_multi_repo_cockpit_plain(snapshot)
    assert "No enrolled repositories discovered." in plain


def test_cockpit_server_multi_repo_endpoint(tmp_path: Path) -> None:
    server, url, token = create_cockpit_server(repo_root=tmp_path, include_prs=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = url.split("/?token=", 1)[0]
        endpoint = f"{base_url}/api/multi-repo"

        # Without token -> 401
        try:
            urllib.request.urlopen(endpoint, timeout=5)
            raise AssertionError("Expected 401 Unauthorized without token")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # With bearer token -> 200 JSON matching multi-repo cockpit schema
        req = urllib.request.Request(
            endpoint,
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["schema_version"] == MULTI_REPO_COCKPIT_SCHEMA_VERSION
        assert isinstance(payload["totals"], dict)
        assert isinstance(payload["repos"], list)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_lag_metrics_and_malformed_heartbeat_timestamps(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh-lag"
    stale = tmp_path / "stale-lag"
    bad_ts = tmp_path / "bad-ts"

    _write_json(
        fresh / ".ops" / "autopilot_daemon.json",
        {
            "status": "healthy",
            "tick_count": 10,
            "tick_latency_ms": 12.5,
            "last_tick_utc": "2020-01-01T00:00:00Z",
        },
    )
    _write_json(
        stale / ".ops" / "autopilot_daemon.json",
        {
            "status": "healthy",
            "tick_count": 20,
            "tick_latency_ms": 250.0,
            "last_tick_utc": "2025-01-01T00:00:00+00:00",
        },
    )
    _write_json(
        bad_ts / ".ops" / "autopilot_daemon.json",
        {
            "status": "healthy",
            "tick_count": 5,
            "last_tick_utc": "not-a-timestamp",
        },
    )

    snapshot = collect_multi_repo_cockpit([fresh, stale, bad_ts])
    by_name = {repo["repo_name"]: repo for repo in snapshot["repos"]}

    assert by_name["fresh-lag"]["last_tick_age_s"] is not None
    assert by_name["fresh-lag"]["last_tick_age_s"] > 0
    assert by_name["stale-lag"]["last_tick_age_s"] is not None
    assert by_name["fresh-lag"]["last_tick_age_s"] > by_name["stale-lag"]["last_tick_age_s"]
    assert by_name["bad-ts"]["last_tick_age_s"] is None

    totals = snapshot["totals"]
    assert totals["max_tick_latency_ms"] == 250.0
    assert totals["max_tick_age_s"] == by_name["fresh-lag"]["last_tick_age_s"]


def test_organs_health_degraded_and_sanitization_strips_paths_and_lane_tags(tmp_path: Path) -> None:
    repo = tmp_path / "sanitized-app"
    shift_uuid = "11111111-aaaa-bbbb-cccc-222222222222"
    win_prefix = "C:" + "\\Users\\example\\secret.json"
    posix_prefix = "/home/" + "alice/project/state.json"
    tilde_prefix = "~/private/" + "token.txt"

    _write_json(
        repo / ".ops" / "organs_health.json",
        {
            "ghost_hands": {
                "status": "degraded",
                "reason": (
                    f"[L2 builder] cid={shift_uuid} failed reading "
                    f"{win_prefix} {posix_prefix} {tilde_prefix}"
                ),
            }
        },
    )

    snapshot = collect_multi_repo_cockpit([repo])
    repo_entry = snapshot["repos"][0]
    assert repo_entry["status"] == "degraded"
    assert len(repo_entry["degraded_organ_alerts"]) == 1

    plain = render_multi_repo_cockpit_plain(snapshot)
    assert "ghost_hands" in plain
    assert _UUID_PATTERN.search(plain) is None
    assert "cid=" not in plain.lower()
    assert "[L2" not in plain
    assert win_prefix not in plain
    assert posix_prefix not in plain
    assert tilde_prefix not in plain


def test_unreachable_repo_oserror_does_not_stall_sibling_repos(
    tmp_path: Path, monkeypatch
) -> None:
    healthy = tmp_path / "healthy-sibling"
    unreachable = tmp_path / "unreachable-mount"
    _build_healthy_repo(healthy, "33333333-4444-5555-6666-777777777777")

    orig_is_dir = Path.is_dir

    def _flaky_is_dir(self: Path) -> bool:
        if self.name == "unreachable-mount":
            raise OSError("permission denied")
        return orig_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _flaky_is_dir)

    snapshot = collect_multi_repo_cockpit([healthy, unreachable])
    assert snapshot["totals"]["enrolled_repos"] == 2
    assert snapshot["totals"]["healthy_repos"] == 1
    assert snapshot["totals"]["degraded_repos"] == 1
    by_name = {repo["repo_name"]: repo for repo in snapshot["repos"]}
    assert by_name["healthy-sibling"]["status"] == "healthy"
    assert by_name["unreachable-mount"]["exists"] is False
    assert by_name["unreachable-mount"]["status"] == "degraded"
