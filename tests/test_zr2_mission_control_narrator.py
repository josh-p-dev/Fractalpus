"""Behavioral tests for the Plain-English Multi-Train Mission Control Narrator (ZR-2 #7857)."""

from __future__ import annotations

from fractalpus.humanizer import bridge
from fractalpus.humanizer.mission_control_narrator import (
    MissionControlNarrationV1,
    narrate_mission_control,
    redact_mission_text,
)


def test_narrates_multi_train_merges_epics_and_blockers_plainly() -> None:
    result = narrate_mission_control(
        {
            "merge_trains": [
                {"name": "Alpha Lane", "status": "merged", "merged_prs": [7810, 7812]},
                {"name": "Beta Lane", "status": "in_progress", "merged_count": 1},
            ],
            "active_epics": [
                {"number": 7853, "title": "Mission Control Upgrades", "status": "in-progress"},
            ],
            "blockers": [
                {"scope": "Beta Lane", "summary": "Waiting on a passing check."},
            ],
        },
        title="Evening Summary",
    )

    assert isinstance(result, MissionControlNarrationV1)
    text = result.render_plain_text()
    assert "Evening Summary" in text
    assert "Alpha Lane" in text
    assert "#7810" in text and "#7812" in text
    assert "Beta Lane" in text
    assert "Mission Control Upgrades" in text
    assert "Waiting on a passing check." in text
    assert result.counts == {
        "merge_trains": 2,
        "merged_prs": 3,
        "active_epics": 1,
        "blockers": 1,
    }
    assert result.redaction_receipt["zero_raw_leaks"] is True


def test_bucket_a_redaction_strips_paths_usernames_secrets_and_uuids() -> None:
    win_path = "C:" + "\\Users\\" + "alice_dev\\repo\\secret.txt"
    unix_path = "/" + "home/" + "alice_dev/project/config.json"
    fake_token = "sk-" + "1234567890abcdef"
    fake_uuid = "12345678-1234-4123-8123-123456789abc"
    fake_email = "alice.dev" + "@" + "example.org"

    narration = narrate_mission_control(
        merge_trains=[
            {
                "name": f"Lane {fake_uuid}",
                "status": "merged",
                "merged_prs": [f"fix {win_path} token={fake_token}"],
            }
        ],
        active_epics=[
            {
                "id": fake_uuid,
                "title": f"Cleanup {unix_path}",
                "status": "in-review",
                "summary": f"Contact {fake_email} or username=alice_dev",
            }
        ],
        blockers=[f"Auth failed with Bearer {fake_token} at {win_path}"],
        known_usernames=("alice_dev",),
    )

    text = narration.render_plain_text()
    assert win_path not in text
    assert unix_path not in text
    assert fake_token not in text
    assert fake_uuid not in text
    assert fake_email not in text
    assert "alice_dev" not in text
    assert narration.redaction_receipt["zero_raw_leaks"] is True
    assert narration.redaction_receipt["total_redactions"] >= 5


def test_empty_snapshot_reports_honestly_without_fake_green() -> None:
    narration = narrate_mission_control({})
    text = narration.render_plain_text()
    assert "no updates reported yet" in text.lower()
    assert "green" not in text.lower()
    assert narration.counts == {
        "merge_trains": 0,
        "merged_prs": 0,
        "active_epics": 0,
        "blockers": 0,
    }


def test_bridge_wiring_exposes_narrate_mission_control() -> None:
    narration = bridge.narrate_mission_control(
        merge_trains=[{"name": "Core", "status": "unknown"}],
    )
    payload = narration.to_dict()
    assert payload["schema_version"] == "MissionControlNarrationV1"
    assert "status unknown" in payload["summary"]
    assert "merge count unknown" in payload["summary"]
    clean, counts = redact_mission_text("id=12345678-1234-4123-8123-123456789abc")
    assert "[redacted id]" in clean
    assert counts["uuids"] == 1
