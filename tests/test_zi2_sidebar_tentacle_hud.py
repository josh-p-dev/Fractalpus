"""Behavioral unit tests for fractalpus.hud.sidebar_tentacle_hud ([ZI-2] #7774)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.hud.sidebar_tentacle_hud import (
    CHILD_LEVELS,
    PINNED_LEVELS,
    ROLE_LABELS,
    SCHEMA_VERSION,
    STATUS_BADGES,
    build_sidebar_tentacle_hud,
    format_role_label,
    is_stale_or_retired,
    load_sidebar_tentacle_hud,
    normalize_status_badge,
    redact_bucket_a,
    render_sidebar_tentacle_hud,
)

# Synthetic Bucket-A fixture helpers (assembled via concatenation so this file stays clean)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^\s\"']+")
_SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|Bearer\s+\S+)")


def _make_uuid(tag: str) -> str:
    padded = (tag.encode("ascii").hex() + "0" * 12)[:12]
    return f"11111111-2222-4333-8444-{padded}"


def _make_win_path() -> str:
    return "C" + ":\\" + "Users" + "\\" + "alice" + "\\" + "secret" + "\\proj"


def _make_posix_path() -> str:
    return "/" + "home" + "/" + "bob" + "/" + "workspace" + "/repo"


def _make_mac_path() -> str:
    return "/" + "Users" + "/" + "carol" + "/" + "code"


def _make_secret_sk() -> str:
    return "sk" + "-" + "proj" + "TESTKEY1234567890"


def _make_secret_ghp() -> str:
    return "ghp" + "_" + "ABCDEF1234567890abcd"


def _make_bearer() -> str:
    return "Bearer " + "tok" + "en_xyz_987654321"


def _assert_bucket_a_clean(payload_text: str) -> None:
    assert not _UUID_RE.search(payload_text), f"Raw UUID leaked: {payload_text}"
    assert not _WIN_PATH_RE.search(payload_text), f"Windows path leaked: {payload_text}"
    assert not _POSIX_HOME_RE.search(payload_text), f"POSIX home path leaked: {payload_text}"
    assert not _SECRET_RE.search(payload_text), f"Secret token leaked: {payload_text}"


def test_constants_and_role_labels() -> None:
    assert SCHEMA_VERSION == "1.0"
    assert STATUS_BADGES == ("working", "waiting", "blocked", "merged")
    assert {"L0", "L1"}.issubset(PINNED_LEVELS)
    assert {"L2", "L3"}.issubset(CHILD_LEVELS)
    assert isinstance(ROLE_LABELS, dict)
    assert format_role_label("L0", "L0")
    assert format_role_label(None, "L1")


def test_normalize_status_badge_mappings() -> None:
    assert normalize_status_badge("running") == "working"
    assert normalize_status_badge("in_progress") == "working"
    assert normalize_status_badge("active") == "working"
    assert normalize_status_badge("idle") == "waiting"
    assert normalize_status_badge("queued") == "waiting"
    assert normalize_status_badge("waiting") == "waiting"
    assert normalize_status_badge(None) == "waiting"
    assert normalize_status_badge("blocked") == "blocked"
    assert normalize_status_badge("failed") == "blocked"
    assert normalize_status_badge("error") == "blocked"
    assert normalize_status_badge("merged") == "merged"
    assert normalize_status_badge("done") == "merged"
    assert normalize_status_badge("completed") == "merged"


def test_pinned_tentacles_ordering_and_separation() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    l0_cid = _make_uuid("l0main")
    l1_b_cid = _make_uuid("l1beta")
    l1_a_cid = _make_uuid("l1alpha")
    l2_cid = _make_uuid("l2leaf")

    bus_dir = {
        "entries": [
            {
                "cid": l1_b_cid,
                "slug": f"hud-lead-{l1_b_cid}",
                "level": "L1",
                "role": "domain_lead",
                "status": "running",
                "updated_at": now.isoformat(),
            },
            {
                "cid": l2_cid,
                "parent_cid": l1_a_cid,
                "slug": "hud-feature",
                "level": "L2",
                "role": "feature_coord",
                "status": "active",
                "updated_at": now.isoformat(),
            },
            {
                "cid": l0_cid,
                "slug": "command-deck",
                "level": "L0",
                "role": "orchestrator",
                "status": "active",
                "updated_at": now.isoformat(),
            },
            {
                "cid": l1_a_cid,
                "slug": "alpha-lead",
                "level": "L1",
                "role": "domain_lead",
                "status": "idle",
                "updated_at": now.isoformat(),
            },
        ]
    }

    hud = build_sidebar_tentacle_hud(bus_dir, now_utc=now)
    pinned = hud["pinned_tentacles"]
    assert len(pinned) == 3
    assert [p["level"] for p in pinned] == ["L0", "L1", "L1"]
    assert pinned[1]["slug"] == "alpha-lead"
    assert all(p["pinned"] is True for p in pinned)
    assert all(isinstance(p["role_label"], str) and p["role_label"] for p in pinned)
    _assert_bucket_a_clean(json.dumps(hud))


def test_hierarchical_child_rollup_and_counts() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    l1_cid = _make_uuid("l1parent")
    bus_dir = {
        "entries": [
            {
                "cid": l1_cid,
                "slug": "hud-domain",
                "level": "L1",
                "role": "domain_lead",
                "status": "working",
                "owned_epics": ["ZI-2"],
                "updated_at": now.isoformat(),
            },
            {
                "cid": _make_uuid("l2work"),
                "parent_cid": l1_cid,
                "slug": "hud-l2-work",
                "level": "L2",
                "status": "in_progress",
                "updated_at": now.isoformat(),
            },
            {
                "cid": _make_uuid("l2wait"),
                "parent_cid": l1_cid,
                "slug": "hud-l2-wait",
                "level": "L2",
                "status": "idle",
                "updated_at": now.isoformat(),
            },
            {
                "cid": _make_uuid("l3blk"),
                "parent_cid": l1_cid,
                "slug": "hud-l3-blk",
                "level": "L3",
                "status": "blocked",
                "updated_at": now.isoformat(),
            },
            {
                "cid": _make_uuid("l3mrg"),
                "parent_cid": l1_cid,
                "slug": "hud-l3-mrg",
                "level": "L3",
                "status": "merged",
                "pr_state": "merged",
                "updated_at": now.isoformat(),
            },
        ]
    }

    hud = build_sidebar_tentacle_hud(bus_dir, now_utc=now)
    assert len(hud["pinned_tentacles"]) == 1
    parent = hud["pinned_tentacles"][0]
    counts = parent["child_counts"]
    assert counts["total"] == 4
    assert counts["l2"] == 2
    assert counts["l3"] == 2
    assert counts["working"] == 1
    assert counts["waiting"] == 1
    assert counts["blocked"] == 1
    assert counts["merged"] == 1
    assert len(parent["children"]) == 4
    assert hud["orphan_lanes"] == []


def test_owned_epics_and_merge_train_projection() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    bus_dir = {
        "entries": [
            {
                "cid": _make_uuid("l0epics"),
                "slug": "deck",
                "level": "L0",
                "status": "working",
                "owned_epics": ["ZI-2", "HQ-1"],
                "updated_at": now.isoformat(),
            }
        ]
    }

    hud_list = build_sidebar_tentacle_hud(
        bus_dir,
        merge_train=[
            {"pr": 7774, "state": "open", "title": "Sidebar HUD"},
            {"pr": 7770, "state": "merged", "title": "Prior PR"},
        ],
        now_utc=now,
    )
    assert hud_list["pinned_tentacles"][0]["owned_epics"] == ["ZI-2", "HQ-1"]
    assert hud_list["merge_train"]
    assert hud_list["summary"]

    hud_dict = build_sidebar_tentacle_hud(
        bus_dir,
        merge_train={"queued": 2, "merged": 5, "items": [{"pr": 7774, "state": "queued"}]},
        now_utc=now,
    )
    assert hud_dict["merge_train"]
    assert hud_dict["summary"]


def test_strict_bucket_a_redaction() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    raw_uuid = _make_uuid("secret")
    win_path = _make_win_path()
    posix_path = _make_posix_path()
    mac_path = _make_mac_path()
    sk = _make_secret_sk()
    ghp = _make_secret_ghp()
    bearer = _make_bearer()

    sample = f"cid={raw_uuid} win={win_path} lin={posix_path} mac={mac_path} {sk} {ghp} {bearer}"
    _assert_bucket_a_clean(redact_bucket_a(sample))

    bus_dir = {
        "entries": [
            {
                "cid": raw_uuid,
                "slug": f"lane-{raw_uuid}",
                "level": "L1",
                "role": f"lead at {win_path} {posix_path} {mac_path}",
                "status": "working",
                "owned_epics": [f"ZI-2 {sk} {ghp} {bearer}"],
                "updated_at": now.isoformat(),
            }
        ]
    }
    hud = build_sidebar_tentacle_hud(bus_dir, now_utc=now)
    _assert_bucket_a_clean(json.dumps(hud))


def test_stale_and_retired_filtering() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(hours=10)).isoformat()
    fresh_ts = (now - timedelta(minutes=5)).isoformat()

    assert is_stale_or_retired({"status": "retired"}, now_utc=now) is True
    assert is_stale_or_retired({"status": "archived"}, now_utc=now) is True
    assert is_stale_or_retired({"status": "closed"}, now_utc=now) is True
    assert is_stale_or_retired({"status": "active", "updated_at": fresh_ts}, now_utc=now) is False
    assert is_stale_or_retired({"status": "merged", "updated_at": fresh_ts}, now_utc=now) is False
    assert (
        is_stale_or_retired(
            {"status": "active", "updated_at": old_ts},
            max_age_seconds=3600,
            now_utc=now,
        )
        is True
    )

    bus_dir = {
        "entries": [
            {"cid": _make_uuid("act"), "slug": "active-l1", "level": "L1", "status": "working", "updated_at": fresh_ts},
            {"cid": _make_uuid("mrg"), "slug": "merged-l1", "level": "L1", "status": "merged", "updated_at": fresh_ts},
            {"cid": _make_uuid("ret"), "slug": "retired-l1", "level": "L1", "status": "retired", "updated_at": fresh_ts},
            {"cid": _make_uuid("arc"), "slug": "archived-l1", "level": "L1", "status": "archived", "updated_at": fresh_ts},
            {"cid": _make_uuid("cls"), "slug": "closed-l1", "level": "L1", "status": "closed", "updated_at": fresh_ts},
            {"cid": _make_uuid("old"), "slug": "stale-l1", "level": "L1", "status": "working", "updated_at": old_ts},
        ]
    }

    hud = build_sidebar_tentacle_hud(bus_dir, now_utc=now, max_stale_seconds=3600)
    slugs = [p["slug"] for p in hud["pinned_tentacles"]]
    assert "active-l1" in slugs
    assert "merged-l1" in slugs
    assert "retired-l1" not in slugs
    assert "archived-l1" not in slugs
    assert "closed-l1" not in slugs
    assert "stale-l1" not in slugs
    assert hud["summary"]["filtered_retired_count"] >= 3


def test_load_sidebar_tentacle_hud_tmp_and_missing(tmp_path: Path) -> None:
    missing = load_sidebar_tentacle_hud(tmp_path / "does_not_exist")
    assert missing["schema_version"] == SCHEMA_VERSION
    assert missing["pinned_tentacles"] == []

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    now_iso = datetime.now(timezone.utc).isoformat()
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "cid": _make_uuid("diskl0"),
                        "slug": "disk-deck",
                        "level": "L0",
                        "status": "working",
                        "updated_at": now_iso,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "DONE.json").write_text(
        json.dumps({"slug": "disk-deck", "status": "merged", "epic": "ZI-2"}),
        encoding="utf-8",
    )

    loaded = load_sidebar_tentacle_hud(ops_dir)
    assert loaded["schema_version"] == SCHEMA_VERSION
    assert len(loaded["pinned_tentacles"]) == 1
    assert loaded["pinned_tentacles"][0]["slug"] == "disk-deck"
    _assert_bucket_a_clean(json.dumps(loaded))


def test_render_sidebar_tentacle_hud_readable_and_redacted() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    raw_uuid = _make_uuid("render")
    hud = build_sidebar_tentacle_hud(
        {
            "entries": [
                {
                    "cid": raw_uuid,
                    "slug": "command-deck",
                    "level": "L0",
                    "status": "working",
                    "owned_epics": ["ZI-2"],
                    "updated_at": now.isoformat(),
                }
            ]
        },
        now_utc=now,
    )
    rendered = render_sidebar_tentacle_hud(hud)
    assert isinstance(rendered, str)
    assert "command-deck" in rendered
    assert "L0" in rendered
    _assert_bucket_a_clean(rendered)


def test_control_room_stream_live_consumes_sidebar_tentacle_hud(tmp_path: Path) -> None:
    from fractalpus.hud.control_room_stream import (
        ControlRoomFrameStreamer,
        render_mission_control_frame,
    )

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    now_iso = datetime.now(timezone.utc).isoformat()
    l1_cid = _make_uuid("liveparent")
    l2_cid = _make_uuid("livechild")
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "entries": {
                    "@l1-hud": {
                        "conversation_id": l1_cid,
                        "slug": "hud-domain",
                        "level": "L1",
                        "role": "domain_lead",
                        "status": "working",
                        "owned_epics": ["ZI-2"],
                        "updated_at": now_iso,
                    },
                    "@l2-sidebar": {
                        "conversation_id": l2_cid,
                        "parent_cid": l1_cid,
                        "slug": "sidebar-wave",
                        "level": "L2",
                        "role": "feature_lead",
                        "status": "in-review",
                        "pr_state": "open",
                        "updated_at": now_iso,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    streamer = ControlRoomFrameStreamer(tmp_path)
    frame = streamer.next_frame()
    sidebar_hud = frame["sidebar_hud"]
    assert sidebar_hud["schema_version"] == SCHEMA_VERSION
    assert sidebar_hud["summary"]["pinned_count"] == 1
    assert sidebar_hud["summary"]["child_count"] == 1
    assert sidebar_hud["pinned_tentacles"][0]["slug"] == "hud-domain"
    assert sidebar_hud["pinned_tentacles"][0]["children"][0]["slug"] == "sidebar-wave"

    rendered = render_mission_control_frame(frame)
    assert "Sidebar Tentacle HUD" in rendered
    assert "[PIN L1] hud-domain" in rendered
    assert "[L2] sidebar-wave" in rendered
    _assert_bucket_a_clean(json.dumps(frame))
    _assert_bucket_a_clean(rendered)
