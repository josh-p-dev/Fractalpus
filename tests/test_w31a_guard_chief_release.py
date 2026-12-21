"""Regression tests for Issue #738: chief_of_staff L1 release/version-bump/commit prep exemption."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "hooks") not in sys.path:
    sys.path.insert(0, str(ROOT / "hooks"))

import fractal_topology_guard as guard  # noqa: E402


def _run_cmd_payload(
    cmd: str,
    *,
    role: str,
    artifact_dir: Path,
    conversation_id: str,
    ws_root: Path,
) -> dict:
    return {
        "level": "L1",
        "role": role,
        "conversationId": conversation_id,
        "artifactDirectoryPath": str(artifact_dir),
        "cwd": str(ws_root),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd},
        },
    }


def _is_hard_block(resp: dict) -> bool:
    return (
        resp.get("decision") == "deny"
        and "HARD BLOCK:" in str(resp.get("reason") or "")
    )


def test_chief_of_staff_l1_release_prep_does_not_hard_block(tmp_path: Path) -> None:
    """chief_of_staff L1 running >=8 release/version-bump/commit prep commands is exempt."""
    cmds = [
        "fractalpus version",
        "fractalpus release --dry-run",
        "python scripts/bump_version.py --target 2.3.0",
        "pytest tests/test_w31a_guard_chief_release.py",
        "git add plugin.json pyproject.toml",
        'git commit -m "chore(release): Fractalpus v2.3.0"',
        "git tag v2.3.0",
        "git push -u origin release/v2.3.0",
        "git push origin v2.3.0",
        "gh release view v2.3.0",
    ]
    for cmd in cmds:
        resp = guard.handle_payload(
            _run_cmd_payload(
                cmd,
                role="chief_of_staff",
                artifact_dir=tmp_path / "cos",
                conversation_id="cos-l1-release",
                ws_root=ROOT,
            )
        )
        assert not _is_hard_block(resp), f"Unexpected HARD BLOCK on chief_of_staff cmd {cmd!r}: {resp}"


def test_non_chief_l1_zero_children_still_hard_blocks(tmp_path: Path) -> None:
    """Non-chief_of_staff L1 running >=8 non-exempt commands with zero children STILL hard-blocks."""
    cmds = [f"node -e 'console.log({i})'" for i in range(8)]
    last_resp: dict = {}
    for cmd in cmds:
        last_resp = guard.handle_payload(
            _run_cmd_payload(
                cmd,
                role="builder",
                artifact_dir=tmp_path / "builder",
                conversation_id="builder-l1-unbranched",
                ws_root=ROOT,
            )
        )
    assert _is_hard_block(last_resp), f"Expected HARD BLOCK on non-chief L1, got: {last_resp}"
    assert "non-exempt shell commands with zero child launches" in str(last_resp.get("reason") or "")


def test_cos_ops_still_blocks_force_push_and_main_push() -> None:
    """chief_of_staff release exemption never allows force-push or push to main/master."""
    assert guard._is_exempt_cos_ops_cmd("git push -u origin release/v2.3.0")
    assert guard._is_exempt_cos_ops_cmd("git push origin v2.3.0")
    assert not guard._is_exempt_cos_ops_cmd("git push origin main")
    assert not guard._is_exempt_cos_ops_cmd("git push origin master")
    assert not guard._is_exempt_cos_ops_cmd("git push --force origin release/v2.3.0")
    assert not guard._is_exempt_cos_ops_cmd("git push -f origin release/v2.3.0")
