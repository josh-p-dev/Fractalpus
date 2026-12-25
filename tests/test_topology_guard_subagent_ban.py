"""Regression tests for coordinator invoke_subagent fail-closed allowlist."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hooks.fractal_topology_guard as ftg  # noqa: E402


@pytest.mark.parametrize(
    ("level", "expected_next"),
    [
        ("L0", "L1"),
        ("L1", "L2"),
        ("L2", "L3"),
    ],
)
@pytest.mark.parametrize("sub_type", ["research", "self", "custom", None])
def test_coordinator_invoke_subagent_blocked(
    tmp_path: Path,
    level: str,
    expected_next: str,
    sub_type: str | None,
) -> None:
    args: dict[str, str] = {"Task": "inspect codebase"}
    if sub_type is not None:
        args["TypeName"] = sub_type

    res = ftg.handle_payload(
        {
            "cwd": str(tmp_path),
            "level": level,
            "toolCall": {"name": "invoke_subagent", "args": args},
        }
    )

    assert res.get("decision") == "deny", res
    reason = res.get("reason", "")
    assert "fractalpus bus launch --manifest" in reason, reason
    assert f"fractalpus bus launch-one --level {expected_next}" in reason, reason
    shown = sub_type or "<omitted>"
    assert f'TypeName="{shown}"' in reason, reason


@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
@pytest.mark.parametrize("sub_type", ["browser", "image-generator"])
def test_coordinator_tool_native_subagents_allowed(
    tmp_path: Path,
    level: str,
    sub_type: str,
) -> None:
    res = ftg.handle_payload(
        {
            "cwd": str(tmp_path),
            "level": level,
            "toolCall": {
                "name": "invoke_subagent",
                "args": {"TypeName": sub_type, "Task": "tool-native action"},
            },
        }
    )

    assert res == {"decision": "allow"}, res


@pytest.mark.parametrize("sub_type", ["research", "self"])
def test_l3_native_subagents_allowed(tmp_path: Path, sub_type: str) -> None:
    res = ftg.handle_payload(
        {
            "cwd": str(tmp_path),
            "level": "L3",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {"TypeName": sub_type, "Task": "leaf investigation"},
            },
        }
    )

    assert res == {"decision": "allow"}, res
