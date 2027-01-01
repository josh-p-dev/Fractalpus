"""Tests for AR-2 live multi-train executive swarm digest exporter."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.hud.executive_swarm_digest import (
    ExecutiveSwarmDigestV1,
    build_executive_swarm_digest,
    export_executive_swarm_digest,
)
from fractalpus.humanizer.founder_briefing_generator import (
    export_founder_briefing_digest,
    generate_founder_briefing,
)


def test_multi_train_velocity_alpha_beta_gamma_and_delta() -> None:
    digest = build_executive_swarm_digest(
        trains=[
            {"name": "Alpha", "status": "active", "prs_merged": 12, "epics_closed": 3},
            {"name": "Beta", "status": "active", "prs_merged": 8, "epics_closed": 2},
            {"name": "Gamma", "status": "active", "prs_merged": 5, "epics_closed": 1},
            {"name": "Delta", "status": "paused", "prs_merged": None, "notes": "Waiting on CI"},
        ],
        title="Session Swarm Digest",
    )

    assert isinstance(digest, ExecutiveSwarmDigestV1)
    assert digest.schema_version == "ExecutiveSwarmDigestV1"
    assert digest.total_prs_merged == 25
    assert len(digest.trains) == 4

    payload = digest.to_dict()
    assert payload["total_prs_merged"] == 25
    assert [t["name"] for t in payload["trains"]] == ["Alpha", "Beta", "Gamma", "Delta"]

    md = digest.render_markdown()
    assert "## Executive Summary" in md
    assert "## Multi-Train Velocity" in md
    assert "**Alpha**" in md
    assert "**Beta**" in md
    assert "**Gamma**" in md
    assert "**Delta**" in md
    assert "PR count not reported" in md
    assert "Waiting on CI" in md


def test_closed_epics_release_cadence_and_url_rejection() -> None:
    digest = build_executive_swarm_digest(
        closed_epics=[
            {
                "title": "Telemetry Hardening",
                "status": "closed",
                "ref": "8050",
                "url": "https://github.com/josh-p-dev/Fractalpus/issues/8050",
            },
            {
                "title": "Unsafe Link Epic",
                "status": "closed",
                "ref": "8051",
                "url": "javascript:alert(1)",
            },
        ],
        releases=[
            {
                "tag": "v5.21.46",
                "status": "published",
                "sha": "abc1234",
                "url": "https://github.com/josh-p-dev/Fractalpus/releases/tag/v5.21.46",
                "notes": "Live verified",
            },
            {
                "tag": "v5.21.47",
                "status": "pending",
                "sha": "def5678",
                "url": "file:///etc/passwd",
            },
        ],
    )

    assert digest.total_epics_closed == 2
    payload = digest.to_dict()
    assert payload["closed_epics"][0]["ref"] == "#8050"
    assert "url" in payload["closed_epics"][0]
    assert "url" not in payload["closed_epics"][1]
    assert payload["release_cadence"][0]["sha"] == "abc1234"
    assert "url" in payload["release_cadence"][0]
    assert "url" not in payload["release_cadence"][1]

    md = digest.render_markdown()
    assert "## Closed Epics" in md
    assert "## Release Cadence" in md
    assert "Telemetry Hardening" in md
    assert "v5.21.46" in md
    assert "abc1234" in md
    assert "javascript:" not in md
    assert "file://" not in md


def test_atomic_export_writes_json_and_markdown_without_leftover_tmp(tmp_path: Path) -> None:
    digest = build_executive_swarm_digest(
        trains=[{"name": "Alpha", "status": "active", "prs_merged": 4}],
        closed_epics=[{"title": "Core Digest", "status": "closed", "ref": "8053"}],
        releases=[{"tag": "v5.21.46", "status": "published", "sha": "1122334"}],
    )

    json_path = tmp_path / "out" / "digest.json"
    md_path = tmp_path / "out" / "digest.md"
    written = export_executive_swarm_digest(digest, json_path=json_path, markdown_path=md_path)

    assert written == {"json": str(json_path), "markdown": str(md_path)}
    assert json.loads(json_path.read_text(encoding="utf-8")) == digest.to_dict()
    assert md_path.read_text(encoding="utf-8") == digest.render_markdown() + "\n"
    assert list(json_path.parent.glob("*.tmp")) == []


def test_bucket_a_redaction_blocks_all_sensitive_leaks(tmp_path: Path) -> None:
    fake_uuid = "12345678-1234-1234-1234-1234567890ab"
    fake_secret = "sk" + "-" + "ABCDEFGHJKLMNPQRSTUVWXYZ1234"
    win_path = "C:" + "\\Users\\" + "alice" + "\\project\\secret.txt"
    posix_path = "/home/" + "alice" + "/workspace/file.py"
    fake_email = "alice" + "@" + "example.com"
    fake_user = "alice_ops"

    digest = build_executive_swarm_digest(
        trains=[
            {
                "name": f"Alpha {fake_user}",
                "status": "active",
                "prs_merged": 2,
                "notes": f"cid={fake_uuid} key={fake_secret} path={win_path} posix={posix_path} mail={fake_email}",
            }
        ],
        closed_epics=[
            {
                "title": f"Fix {win_path} for {fake_user}",
                "status": "closed",
                "ref": fake_uuid,
            }
        ],
        releases=[
            {
                "tag": "v1.0.0",
                "status": "published",
                "sha": fake_uuid,
                "notes": f"contact {fake_email}",
            }
        ],
        known_usernames=[fake_user],
    )

    json_path = tmp_path / "redacted.json"
    md_path = tmp_path / "redacted.md"
    export_founder_briefing_digest(digest, json_path=json_path, markdown_path=md_path)

    rendered = digest.render_markdown()
    serialized = json.dumps(digest.to_dict())
    disk_json = json_path.read_text(encoding="utf-8")
    disk_md = md_path.read_text(encoding="utf-8")

    for blob in (rendered, serialized, disk_json, disk_md):
        assert fake_uuid not in blob
        assert fake_secret not in blob
        assert win_path not in blob
        assert posix_path not in blob
        assert fake_email not in blob
        assert fake_user not in blob

    assert digest.redaction_counts["secrets"] >= 1
    assert digest.redaction_counts["paths"] >= 2
    assert digest.redaction_counts["uuids"] >= 1
    assert digest.redaction_counts["usernames"] >= 2


def test_honesty_ladder_empty_inputs() -> None:
    digest = build_executive_swarm_digest()
    assert digest.total_prs_merged == 0
    assert digest.total_epics_closed == 0
    assert digest.trains == []
    assert digest.closed_epics == []
    assert digest.release_cadence == []
    assert "no swarm activity reported yet" in digest.headline.lower()
    md = digest.render_markdown()
    assert "No merge trains reported yet." in md
    assert "No closed epics recorded yet." in md
    assert "No releases recorded yet." in md


def test_founder_briefing_backward_compat_and_swarm_digest_wiring() -> None:
    legacy = generate_founder_briefing(
        merged_epics=[{"title": "Legacy Epic", "status": "merged", "pr_count": 3, "ref": "101"}],
        velocity={"prs_merged": 3, "epics_closed": 1},
    )
    assert legacy.swarm_digest is None
    assert "swarm_digest" not in legacy.to_dict()
    assert "## Multi-Train Velocity" not in legacy.render_markdown()

    wired = generate_founder_briefing(
        merged_epics=[{"title": "AR-2", "status": "closed", "pr_count": 1, "ref": "8053"}],
        trains=[{"name": "Alpha", "status": "active", "prs_merged": 7}],
        releases=[{"tag": "v5.21.46", "status": "published", "sha": "9988776"}],
    )
    assert wired.swarm_digest is not None
    payload = wired.to_dict()
    assert "swarm_digest" in payload
    assert payload["swarm_digest"]["total_prs_merged"] == 7
    assert payload["swarm_digest"]["total_epics_closed"] == 1
    md = wired.render_markdown()
    assert "## Multi-Train Velocity" in md
    assert "## Release Cadence" in md
    assert "v5.21.46" in md
