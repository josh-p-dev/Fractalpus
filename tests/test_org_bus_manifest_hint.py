"""Unit tests for org_bus manifest schema validation and issue-binding hints."""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402

REQUIRED_MINIMAL_FIELDS = (
    "conversations",
    "slot",
    "brief_file",
    "owned_globs",
    "epic_issue",
    "ticket_issue",
)


def _assert_all_minimal_fields(text: str) -> None:
    for field in REQUIRED_MINIMAL_FIELDS:
        assert field in text, f"Missing minimal manifest field {field!r} in: {text}"


def test_validate_launch_manifest_schema_non_dict() -> None:
    err = org_bus._validate_launch_manifest_schema([])
    assert isinstance(err, dict)
    assert "error" in err
    assert "example" in err
    assert "hint" in err
    _assert_all_minimal_fields(json.dumps(err))


def test_validate_launch_manifest_schema_unknown_top_level_key_slots() -> None:
    err = org_bus._validate_launch_manifest_schema({"slots": []})
    assert isinstance(err, dict)
    assert "unknown_keys" in err
    assert "allowed_keys" in err
    assert "Did you mean 'conversations' instead of 'slots'?" in err["hint"]
    _assert_all_minimal_fields(json.dumps(err))


@pytest.mark.parametrize("manifest", [{}, {"conversations": []}])
def test_validate_launch_manifest_schema_empty_or_missing_conversations(
    manifest: dict,
) -> None:
    err = org_bus._validate_launch_manifest_schema(manifest)
    assert isinstance(err, dict)
    assert "error" in err
    assert "example" in err
    assert "hint" in err
    _assert_all_minimal_fields(json.dumps(err))


@pytest.mark.parametrize("level", ["l1", "l2"])
def test_enforce_gh_issue_binding_l1_l2_missing_includes_minimal_fields(
    monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setattr(
        org_bus.config_loader,
        "resolve_github",
        lambda cwd=None: {"repo": "owner/repo", "enforce_issue_binding": True},
    )
    with pytest.raises(ValueError) as exc_info:
        org_bus._enforce_gh_issue_binding(
            slot="lane_1",
            level=level,
            epic_issue="",
            ticket_issue="",
        )
    _assert_all_minimal_fields(str(exc_info.value))


def test_enforce_gh_issue_binding_l3_missing_includes_minimal_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        org_bus.config_loader,
        "resolve_github",
        lambda cwd=None: {"repo": "owner/repo", "enforce_issue_binding": True},
    )
    with pytest.raises(ValueError) as exc_info:
        org_bus._enforce_gh_issue_binding(
            slot="leaf_1",
            level="l3",
            epic_issue="",
            ticket_issue="",
            parent_issue="",
        )
    _assert_all_minimal_fields(str(exc_info.value))
