"""Behavioral tests for the Plain-English Live Multi-Agent Control Room Stream."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from fractalpus.commands.organism_hud_cmd import (
    COMMAND_SPEC,
    cmd_organism_hud,
    register_parser,
)
from fractalpus.hud import (
    HEALTH_BADGES,
    SCHEMA_VERSION,
    collect_control_room_snapshot,
    emit_control_room_jsonl,
    format_control_room_jsonl,
    render_control_room_plain_english,
    render_control_room_view,
    stream_control_room_events,
)

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
DUAL_SURFACE_HINT_RE = re.compile(r"\[([a-z0-9-]+)\]\(slashCommand;([a-z0-9-]+)\)")
BAD_MAXX_RE = re.compile(r"\b[a-z]+-(?:max|maxx)\b|\b(?:ambition|turbo|ultra|speed)max\b", re.IGNORECASE)

# Deterministic synthetic UUIDs used only in test fixtures.
CID_L1_EPIC = "11111111-1111-4111-8111-111111111111"
CID_L2_API = "22222222-2222-4222-8222-222222222222"
CID_L3_IMPL = "33333333-3333-4333-8333-333333333333"
CID_L2_AUTH = "44444444-4444-4444-8444-444444444444"
CID_SNIPER_HOTFIX = "55555555-5555-4555-8555-555555555555"
CID_STANDALONE = "66666666-6666-4666-8666-666666666666"
CID_ARCHIVED = "77777777-7777-4777-8777-777777777777"
CID_ALERT_EMBEDDED = "88888888-8888-4888-8888-888888888888"
CID_TITLE_EMBEDDED = "99999999-9999-4999-8999-999999999999"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(row) for row in rows)
    if content:
        content += "\n"
    path.write_text(content, encoding="utf-8")


def _build_rich_repo(tmp_path: Path) -> Path:
    """Create a realistic repo + sibling *-ops fixture exercising all control-room features."""
    repo = tmp_path / "demo-repo"
    ops = repo / ".ops"
    sibling_ops = tmp_path / "demo-repo-ops"
    ops.mkdir(parents=True, exist_ok=True)
    sibling_ops.mkdir(parents=True, exist_ok=True)

    # Minimal pyproject.toml so default organism-hud works on the same repo.
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo-repo"\nversion = "5.0.0"\n',
        encoding="utf-8",
    )

    # --- Primary .ops/shifts/*.json ---
    _write_json(
        ops / "shifts" / "l1_control_room.json",
        {
            "conversation_id": CID_L1_EPIC,
            "slot": "l1_control_room",
            "level": "L1",
            "role": "l1_domain_lead",
            "epic": "Control Room v1",
            "title": f"Lead Control Room rollout ({CID_TITLE_EMBEDDED})",
            "status": "running",
            "branch": "feat/control-room-epic",
            "hdesk_name": "hd_secret_desk_01",
            "budget_reservation_id": "resv_internal_001",
            "pre_dispatch_binding": "bind_internal_001",
        },
    )
    _write_json(
        ops / "shifts" / "l2_api.json",
        {
            "conversation_id": CID_L2_API,
            "parent_cid": CID_L1_EPIC,
            "slot": "l2_api",
            "level": "L2",
            "role": "l2_coordinator",
            "epic": "Control Room v1",
            "title": "Coordinate HUD stream API",
            "status": "in-review",
            "branch": "feat/cr-api-stream",
            "pr_number": 5651,
            "pr_url": "https://github.com/example/demo-repo/pull/5651",
        },
    )
    _write_json(
        ops / "shifts" / "l3_impl.json",
        {
            "conversation_id": CID_L3_IMPL,
            "parent_cid": CID_L2_API,
            "slot": "l3_impl",
            "level": "L3",
            "role": "l3_implementer",
            "epic": "Control Room v1",
            "title": "Implement snapshot collector",
            "status": "running",
            "branch": "feat/cr-impl",
        },
    )
    # Staleness file MUST be ignored.
    _write_json(
        ops / "shifts" / "l1_control_room.staleness.json",
        {
            "conversation_id": CID_L1_EPIC,
            "stale": True,
            "note": "must be ignored as non-shift card",
        },
    )
    # Explicitly archived shift card MUST be excluded when include_archived=False.
    _write_json(
        ops / "shifts" / "archived_old.json",
        {
            "conversation_id": CID_ARCHIVED,
            "slot": "l2_archived",
            "level": "L2",
            "epic": "Legacy Archive",
            "title": "Retired legacy migration",
            "status": "archived",
        },
    )

    # --- Sibling demo-repo-ops/shifts/*.json ---
    _write_json(
        sibling_ops / "shifts" / "l2_auth.json",
        {
            "conversation_id": CID_L2_AUTH,
            "parent_cid": CID_L1_EPIC,
            "slot": "l2_auth",
            "level": "L2",
            "role": "l2_auth_lead",
            "epic": "Control Room v1",
            "title": "Resolve login approval gate",
            "status": "needs-human",
            "branch": "feat/cr-auth-gate",
            "reason": "Waiting on human login/MFA confirmation",
        },
    )
    _write_json(
        sibling_ops / "shifts" / "sniper_hotfix.json",
        {
            "conversation_id": CID_SNIPER_HOTFIX,
            "parent_cid": CID_L2_API,
            "slot": "sniper_hotfix",
            "level": "sniper",
            "role": "sniper",
            "epic": "Control Room v1",
            "title": "Patch flaky CI check",
            "status": "blocked",
            "branch": "fix/ci-flaky-check",
            "reason": "Gate check failed on Windows runner",
        },
    )
    _write_json(
        sibling_ops / "shifts" / "standalone_wave.json",
        {
            "conversation_id": CID_STANDALONE,
            "slot": "l2_standalone",
            "level": "L2",
            "role": "l2_standalone",
            "title": "Standalone docs polish",
            "status": "running",
            "branch": "docs/polish",
        },
    )
    _write_json(
        sibling_ops / "shifts" / "sniper_hotfix.staleness.json",
        {
            "conversation_id": CID_SNIPER_HOTFIX,
            "stale": False,
        },
    )

    # --- Bus directory ---
    _write_json(
        ops / "bus_directory.json",
        {
            "entries": {
                "@l1-control": {
                    "conversation_id": CID_L1_EPIC,
                    "slot": "l1_control_room",
                    "role": "l1_domain_lead",
                    "level": "L1",
                },
                "@l2-api": {
                    "conversation_id": CID_L2_API,
                    "slot": "l2_api",
                    "role": "l2_coordinator",
                    "level": "L2",
                    "parent_cid": CID_L1_EPIC,
                },
                "@sniper-ci": {
                    "conversation_id": CID_SNIPER_HOTFIX,
                    "slot": "sniper_hotfix",
                    "role": "sniper",
                    "level": "sniper",
                    "parent_cid": CID_L2_API,
                },
            }
        },
    )

    # --- PR / Board snapshots ---
    _write_json(
        ops / "pr_snapshot.json",
        [
            {
                "number": 5651,
                "title": "CR-1: Control Room stream",
                "headRefName": "feat/cr-api-stream",
                "state": "OPEN",
                "url": "https://github.com/example/demo-repo/pull/5651",
                "reviewDecision": "REVIEW_REQUIRED",
            }
        ],
    )
    _write_json(
        ops / "board_snapshot.json",
        [
            {
                "number": 5651,
                "title": "Plain-English Live Multi-Agent Control Room Stream",
                "state": "OPEN",
                "labels": ["epic:control-room", "in-review"],
            }
        ],
    )

    # --- Bus inbox (including a .lock file that MUST be skipped) ---
    inbox = ops / "bus_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    _write_json(
        inbox / "msg_001.json",
        {
            "id": "msg-1",
            "from": "@l2-api",
            "to": "@l1-control",
            "severity": "info",
            "summary": f"PR #5651 opened for review by {CID_L2_API}",
            "timestamp_utc": "2026-12-30T20:00:00Z",
        },
    )
    # Lock file with intentionally non-JSON content must be skipped without crashing.
    (inbox / "msg_001.lock").write_text("LOCKED_BY_PID_1234", encoding="utf-8")

    # --- Alerts JSONL ---
    _write_jsonl(
        ops / "alerts.jsonl",
        [
            {
                "severity": "blocked",
                "message": f"Windows CI gate blocked for agent {CID_ALERT_EMBEDDED}",
                "timestamp_utc": "2026-12-30T20:05:00Z",
            },
            {
                "severity": "needs-human",
                "message": f"Human approval required for login gate ({CID_L2_AUTH})",
                "timestamp_utc": "2026-12-30T20:06:00Z",
            },
        ],
    )

    return repo


def _walk_agents(node: dict[str, object]) -> list[dict[str, object]]:
    """Collect agent nodes recursively from any nested tree representation."""
    found: list[dict[str, object]] = []
    if "conversation_id" in node or "slot" in node:
        found.append(node)
    for key in ("children", "agents", "nodes", "l1", "l2", "l3", "snipers"):
        value = node.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    found.extend(_walk_agents(item))
    return found


def _all_snapshot_agents(snapshot: dict[str, object]) -> list[dict[str, object]]:
    agents: list[dict[str, object]] = []
    for key in ("epics", "agents", "hierarchy"):
        value = snapshot.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    agents.extend(_walk_agents(item))
    # Deduplicate by (conversation_id, slot) while preserving order.
    deduped: list[dict[str, object]] = []
    seen: set[tuple[object, object]] = set()
    for agent in agents:
        marker = (agent.get("conversation_id"), agent.get("slot"))
        if marker not in seen:
            seen.add(marker)
            deduped.append(agent)
    return deduped


def test_collect_snapshot_hierarchy_sibling_ops_and_filtering(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)

    snapshot = collect_control_room_snapshot(repo)
    assert snapshot["schema_version"] == SCHEMA_VERSION
    assert tuple(HEALTH_BADGES) == ("running", "in-review", "blocked", "needs-human")

    all_agents = _all_snapshot_agents(snapshot)
    cids = {str(a.get("conversation_id")) for a in all_agents if a.get("conversation_id")}
    slots = {str(a.get("slot")) for a in all_agents if a.get("slot")}

    # Both primary .ops and sibling *-ops shift cards are merged.
    for expected_cid in (
        CID_L1_EPIC,
        CID_L2_API,
        CID_L3_IMPL,
        CID_L2_AUTH,
        CID_SNIPER_HOTFIX,
        CID_STANDALONE,
    ):
        assert expected_cid in cids, f"Missing expected agent cid {expected_cid}; got {cids}"

    # Archived card is excluded by default.
    assert CID_ARCHIVED not in cids

    # Staleness files are ignored and do not show up as agent slots or duplicate entries.
    assert not any("staleness" in s for s in slots)
    assert len([a for a in all_agents if a.get("conversation_id") == CID_L1_EPIC]) == 1

    # Epic grouping includes both the named Epic and Unassigned / Standalone Waves.
    epics = snapshot.get("epics", [])
    assert isinstance(epics, list)
    epic_names = {str(e.get("name") or e.get("title") or "") for e in epics if isinstance(e, dict)}
    assert any("Control Room" in name for name in epic_names), f"Epic names: {epic_names}"
    assert any("Unassigned" in name or "Standalone" in name for name in epic_names), (
        f"Expected standalone epic bucket, got {epic_names}"
    )
    assert "None" not in epic_names

    # Verify nested hierarchy exists for L1 -> L2 -> L3/Sniper under Control Room epic.
    control_epic = next(
        e for e in epics if isinstance(e, dict) and "Control Room" in str(e.get("name") or e.get("title") or "")
    )
    serialized_epic = json.dumps(control_epic)
    assert CID_L1_EPIC in serialized_epic
    assert CID_L2_API in serialized_epic
    assert CID_L3_IMPL in serialized_epic
    assert CID_SNIPER_HOTFIX in serialized_epic
    assert CID_L2_AUTH in serialized_epic

    # Sniper lane is clearly identified.
    sniper_agent = next(a for a in all_agents if a.get("conversation_id") == CID_SNIPER_HOTFIX)
    assert (
        str(sniper_agent.get("level", "")).lower() == "sniper"
        or sniper_agent.get("is_sniper") is True
        or str(sniper_agent.get("slot", "")).startswith("sniper_")
    )


def test_collect_snapshot_detects_all_four_health_badges(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    snapshot = collect_control_room_snapshot(repo)

    all_agents = _all_snapshot_agents(snapshot)
    detected_badges = {str(a.get("health") or a.get("badge") or "") for a in all_agents}
    for badge in ("running", "in-review", "blocked", "needs-human"):
        assert badge in detected_badges, f"Badge {badge!r} not detected; got {detected_badges}"

    rendered = render_control_room_plain_english(snapshot)
    for badge in ("running", "in-review", "blocked", "needs-human"):
        assert f"[{badge}]" in rendered, f"Badge [{badge}] missing in rendered output:\n{rendered}"


def test_plain_english_zero_uuids_default_and_progressive_detail_verbose(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    snapshot = collect_control_room_snapshot(repo)

    default_out = render_control_room_plain_english(snapshot, verbose=False, progressive_detail=False)
    assert default_out.strip()
    assert UUID_RE.search(default_out) is None, (
        f"Raw UUID leaked into default plain-English output:\n{default_out}"
    )

    # Internal jargon soup must be omitted in default mode.
    for jargon in ("cid=", "parent_cid", "hdesk_name", "budget_reservation_id", "pre_dispatch_binding"):
        assert jargon not in default_out, f"Internal jargon {jargon!r} leaked into default output"

    # Both verbose=True and progressive_detail=True reveal UUIDs, branch names, and diagnostics.
    for kwargs in ({"verbose": True}, {"progressive_detail": True}):
        detail_out = render_control_room_plain_english(snapshot, **kwargs)
        assert CID_L1_EPIC in detail_out, f"Expected full CID in detail mode {kwargs}"
        assert "feat/cr-api-stream" in detail_out, f"Expected branch name in detail mode {kwargs}"
        assert "l2_api" in detail_out, f"Expected slot name in detail mode {kwargs}"

    # Convenience wrapper accepts both repo_root and snapshot dict.
    wrapped_from_path = render_control_room_view(repo)
    wrapped_from_snapshot = render_control_room_view(snapshot)
    assert UUID_RE.search(wrapped_from_path) is None
    assert UUID_RE.search(wrapped_from_snapshot) is None


def test_jsonl_streaming_records_are_valid_and_structured(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    snapshot = collect_control_room_snapshot(repo)

    streamed = list(stream_control_room_events(repo))
    assert streamed, "Expected at least one streamed control-room event"

    jsonl_text = format_control_room_jsonl(snapshot)
    emitted_text = emit_control_room_jsonl(repo)

    for text in (jsonl_text, emitted_text):
        lines = [line for line in text.splitlines() if line.strip()]
        assert lines, "Expected non-empty JSONL output"
        event_types: set[str] = set()
        for line in lines:
            record = json.loads(line)
            assert record["schema_version"] == SCHEMA_VERSION
            assert "event_type" in record
            assert "timestamp_utc" in record
            event_types.add(str(record["event_type"]))

        for required_event in (
            "control_room.summary",
            "control_room.epic",
            "control_room.agent",
            "control_room.alert",
        ):
            assert required_event in event_types, (
                f"Missing event_type {required_event!r}; got {event_types}"
            )


def test_dual_surface_action_hints_and_maxx_naming(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    rendered = render_control_room_view(repo)

    hints = DUAL_SURFACE_HINT_RE.findall(rendered)
    assert hints, f"Expected Dual-Surface [cmd](slashCommand;cmd) action hints in:\n{rendered}"
    for label, cmd in hints:
        assert label == cmd, f"Dual-Surface hint mismatch: [{label}](slashCommand;{cmd})"

    assert BAD_MAXX_RE.search(rendered) is None, (
        f"Found non-compliant *maxx spelling (must be double 'xx', no hyphen) in:\n{rendered}"
    )


def test_organism_hud_cli_control_room_stream_and_default_modes(
    tmp_path: Path, capsys
) -> None:
    repo = _build_rich_repo(tmp_path)
    assert COMMAND_SPEC.name == "organism-hud"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # 1. --control-room (default plain-English, zero UUIDs)
    args_cr = parser.parse_args(["organism-hud", "--repo-root", str(repo), "--control-room"])
    assert cmd_organism_hud(args_cr) == 0
    out_cr = capsys.readouterr().out
    assert out_cr.strip()
    assert UUID_RE.search(out_cr) is None
    assert "[running]" in out_cr
    assert "[in-review]" in out_cr
    assert "[blocked]" in out_cr
    assert "[needs-human]" in out_cr

    # 2. --control-room --verbose (progressive detail includes UUIDs + branches)
    args_cr_v = parser.parse_args(
        ["organism-hud", "--repo-root", str(repo), "--control-room", "--verbose"]
    )
    assert cmd_organism_hud(args_cr_v) == 0
    out_cr_v = capsys.readouterr().out
    assert CID_L1_EPIC in out_cr_v
    assert "feat/cr-api-stream" in out_cr_v

    # 3. --stream-jsonl (valid JSONL lines with schema_version == "1.0")
    args_jsonl = parser.parse_args(["organism-hud", "--repo-root", str(repo), "--stream-jsonl"])
    assert cmd_organism_hud(args_jsonl) == 0
    out_jsonl = capsys.readouterr().out
    lines = [line for line in out_jsonl.splitlines() if line.strip()]
    assert len(lines) >= 4
    parsed = [json.loads(line) for line in lines]
    assert all(row["schema_version"] == SCHEMA_VERSION for row in parsed)
    assert any(row["event_type"] == "control_room.epic" for row in parsed)

    # 4. Existing default organism-hud --json remains intact.
    args_json = parser.parse_args(["organism-hud", "--repo-root", str(repo), "--json"])
    assert cmd_organism_hud(args_json) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "schema_version" in payload
    assert "organ_activation_audit" in payload
    assert payload["release_version"]["version"] == "5.0.0"

    # 5. Existing default organism-hud plain remains intact.
    args_plain = parser.parse_args(["organism-hud", "--repo-root", str(repo)])
    assert cmd_organism_hud(args_plain) == 0
    out_plain = capsys.readouterr().out
    assert "5.0.0" in out_plain


def test_missing_ops_directory_is_honest_and_does_not_crash(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir(parents=True, exist_ok=True)

    snapshot = collect_control_room_snapshot(empty_repo)
    assert snapshot["schema_version"] == SCHEMA_VERSION
    assert _all_snapshot_agents(snapshot) == []

    # Rendered plain-English output stays honest and readable with zero UUIDs.
    rendered = render_control_room_plain_english(snapshot)
    assert rendered.strip()
    assert UUID_RE.search(rendered) is None
    lowered = rendered.lower()
    assert any(word in lowered for word in ("no active", "unavailable", "empty", "missing", "0 "))

    # JSONL streaming on an empty repo still emits valid schema_version 1.0 JSONL.
    jsonl_out = emit_control_room_jsonl(empty_repo)
    lines = [line for line in jsonl_out.splitlines() if line.strip()]
    assert lines
    for line in lines:
        rec = json.loads(line)
        assert rec["schema_version"] == SCHEMA_VERSION
        assert "event_type" in rec
