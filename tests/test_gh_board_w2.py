from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402


@pytest.mark.parametrize(
    "raw_path",
    [
        "/etc/passwd",
        "/tmp/foo.py",
        r"C:\workspace\project\foo.py",
        "D:/workspace/bar",
    ],
)
def test_normalize_owned_glob_rejects_absolute_paths(raw_path: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        gh_board.normalize_owned_glob(raw_path)

    msg = str(exc_info.value)
    assert "repo-relative glob" in msg
    assert "output_dir" in msg


@pytest.mark.parametrize(
    ("raw_glob", "expected"),
    [
        ("scripts/org_bus.py", "scripts/org_bus.py"),
        ("./fractalpus/*.py", "fractalpus/*.py"),
        (r"waves\foo\**", "waves/foo/**"),
    ],
)
def test_normalize_owned_glob_accepts_relative_globs(
    raw_glob: str, expected: str
) -> None:
    assert gh_board.normalize_owned_glob(raw_glob) == expected


def test_find_epic_glob_overlaps_detects_write_epic_overlap() -> None:
    epics = [
        {"title": "Epic A", "owned_globs": ["scripts/*.py"]},
        {"title": "Epic B", "owned_globs": ["scripts/org_bus.py"]},
    ]
    overlaps = gh_board.find_epic_glob_overlaps({"epics": epics})
    assert overlaps


@pytest.mark.parametrize(
    "ro_fields",
    [
        {"read_only": True},
        {"mode": "read_only"},
        {"mode": " read_only "},
        {"mode": "READ_ONLY"},
    ],
)
def test_find_epic_glob_overlaps_exempts_read_only_epics(
    ro_fields: dict[str, object],
) -> None:
    epics_vs_write = [
        {"title": "Write Epic", "owned_globs": ["scripts/*.py"]},
        {"title": "Read-Only Epic", "owned_globs": ["scripts/*.py"], **ro_fields},
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_vs_write}) == []

    epics_vs_ro = [
        {"title": "RO A", "owned_globs": ["scripts/*.py"], **ro_fields},
        {"title": "RO B", "owned_globs": ["scripts/*.py"], **ro_fields},
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_vs_ro}) == []


def test_find_epic_glob_overlaps_exempts_read_only_sub_issues_and_catches_write_overlaps() -> (
    None
):
    epics_with_ro_sub = [
        {
            "title": "Write Epic",
            "owned_globs": ["scripts/a.py"],
            "sub_issues": [
                {"title": "Write Sub", "owned_globs": ["scripts/shared.py"]},
                {
                    "title": "RO Sub Bool",
                    "owned_globs": ["scripts/shared.py"],
                    "read_only": True,
                },
                {
                    "title": "RO Sub Mode",
                    "owned_globs": ["scripts/shared.py"],
                    "mode": " read_only ",
                },
            ],
        }
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_with_ro_sub}) == []

    epics_with_write_sub_overlap = [
        {
            "title": "Write Epic 1",
            "owned_globs": ["scripts/a.py"],
            "sub_issues": [
                {"title": "Write Sub 1", "owned_globs": ["scripts/shared.py"]},
            ],
        },
        {
            "title": "Write Epic 2",
            "owned_globs": ["scripts/b.py"],
            "sub_issues": [
                {"title": "Write Sub 2", "owned_globs": ["scripts/*.py"]},
            ],
        },
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_with_write_sub_overlap})
