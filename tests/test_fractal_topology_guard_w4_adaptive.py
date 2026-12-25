"""Wave 4 Adaptive Topology Guard & Config tests (#1580).

Covers:
1. L1 chief_of_staff resolved from real minted pcp_card.json (role, composable_role,
   and hyphenated chief-of-staff normalization) executing full ops command set
   (>= 10 commands, 0 child launches) without [L1-EXEC GUARD] or 8-cmd cap blocks.
2. Negative controls: direct edits, shell writes, swarm add, forbidden git pushes,
   inline python -c, non-CoS L1, L0 (even with chief_of_staff role), L4 launches,
   evil script basename, and interactive_default spoofing prevention.
3. Config-driven topology.sniper_max_files (default 10, custom 3) for L1, L2,
   and velocity_tier == "S", plus undeclared and legacy governance protections.
4. fractalpus.config.json and fractalpus.config.schema.json parity for
   topology.sniper_max_files.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import fractal_topology_guard as guard  # noqa: E402
from scripts import pcp_engine  # noqa: E402


OPS_COMMANDS: list[str] = [
    "gh pr merge 123 --squash",
    "gh pr view 123",
    "gh pr checks 123",
    "gh pr list",
    "gh issue list",
    "gh run list",
    "gh release view v3.1.0",
    "git pull --ff-only",
    "git -C /tmp/repo pull --ff-only",
    "git tag v3.1.0",
    "git push origin v3.1.0",
    "git -C /tmp/repo push origin v3.1.0",
    "git worktree remove /tmp/wt",
    "git worktree prune",
    "git branch -D feat/old",
    "fractalpus upgrade --from-github",
    "fractalpus install",
    "python scripts/borax_stub_audit.py --strict",
    "python scripts/anti_theater_guard.py",
    "python scripts/check_public_hygiene.py",
    "python -B -m fractalpus.rsi.immutable_rails --self-check",
    "python -B hooks/fractal_topology_guard.py --self-test",
    "gh pr view 123 \\\n  --comments # inline posix comment",
    "git -C /tmp/repo `\n  pull --ff-only # inline powershell comment",
]

FORBIDDEN_COS_PUSH_CMDS: list[str] = [
    "git push origin main",
    "git -C /repo push origin main",
    "git push origin master",
    "git push --force origin v3.1.0",
    "git -C /repo push -f origin v3.1.0",
    "git push origin feat/x",
    "git -C /repo push origin feat/x",
]


@pytest.fixture(autouse=True)
def _reset_guard_state() -> Any:
    guard.reset_l0_ops_guard_state()
    guard.reset_l1_execution_guard_state()
    yield
    guard.reset_l0_ops_guard_state()
    guard.reset_l1_execution_guard_state()


def _resp_text(resp: dict[str, Any] | None) -> str:
    return json.dumps(resp) if resp is not None else ""


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("decision") == "deny":
        return True
    if resp.get("permissionDecision") == "deny":
        return True
    if resp.get("terminationBehavior") == "terminate":
        return True
    hook_out = resp.get("hookSpecificOutput")
    if isinstance(hook_out, dict) and hook_out.get("permissionDecision") == "deny":
        return True
    return False


def _is_hard_block(resp: dict[str, Any] | None) -> bool:
    return _is_denied(resp) and "HARD BLOCK:" in _resp_text(resp)


def _mint_pcp_card(
    artifact_dir: Path,
    *,
    conversation_id: str,
    ws_root: Path,
    level: str = "L1",
    role: str | None = None,
    composable_role: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    card_path = artifact_dir / "scratch" / "pcp_card.json"
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card: dict[str, Any] = {
        "conversation_id": conversation_id,
        "workspace_root": str(ws_root),
        "level": level,
    }
    if role is not None:
        card["role"] = role
    if composable_role is not None:
        card["composable_role"] = composable_role
    if extra:
        card.update(extra)
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card_path


def _make_payload(
    *,
    ws_root: Path,
    artifact_dir: Path,
    conversation_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
    level: str | None = None,
    role: str | None = None,
    composable_role: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "cwd": str(ws_root),
        "workspaceRoots": [str(ws_root)],
        "artifactDirectoryPath": str(artifact_dir),
        "conversationId": conversation_id,
    }
    if level is not None:
        payload["level"] = level
    if role is not None:
        payload["role"] = role
    if composable_role is not None:
        payload["composable_role"] = composable_role
    if extra:
        payload.update(extra)
    return payload


def _write_ops_config(ws_root: Path, topology_override: dict[str, Any]) -> None:
    ops_dir = ws_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": topology_override}, indent=2),
        encoding="utf-8",
    )


def _write_full_ops_config(ws_root: Path, config_override: dict[str, Any]) -> None:
    ops_dir = ws_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(config_override, indent=2),
        encoding="utf-8",
    )


def _make_apply_patch(rel_paths: list[str]) -> str:
    sections = [f"*** Update File: {p}\n@@\n-x = 1\n+x = 2" for p in rel_paths]
    return "\n".join(sections)


# ---------------------------------------------------------------------------
# 1. L1 chief_of_staff from real minted pcp_card.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "card_role,card_comp_role,case_id",
    [
        ("chief_of_staff", None, "role_underscore"),
        ("coordinator", "chief_of_staff", "composable_underscore"),
        ("chief-of-staff", None, "role_hyphen"),
        ("coordinator", "chief-of-staff", "composable_hyphen"),
        ("Chief-Of-Staff", None, "role_mixed_case"),
    ],
)
def test_l1_cos_from_minted_pcp_card_allows_all_ops_without_cap(
    tmp_path: Path,
    card_role: str,
    card_comp_role: str | None,
    case_id: str,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / f"art_{case_id}"
    cid = f"cos-w4-{case_id}"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role=card_role,
        composable_role=card_comp_role,
    )

    resolved_card, source, _ = pcp_engine.resolve_shift_card(
        conversation_id=cid,
        artifact_dir=art_dir,
        cwd=ws_root,
    )
    assert source != "interactive_default"
    assert resolved_card.get("level") == "L1"

    # Run every ops command in one session with 0 child launches (len >> 8).
    assert len(OPS_COMMANDS) >= 10
    for cmd in OPS_COMMANDS:
        assert guard._is_exempt_cos_ops_cmd(cmd), f"Expected ops cmd exempt: {cmd!r}"
        payload = _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": cmd},
        )
        resp = guard.handle_payload(payload)
        text = _resp_text(resp)
        assert "[L1-EXEC GUARD]" not in text, f"Unexpected [L1-EXEC GUARD] for {case_id} on {cmd!r}: {resp!r}"
        assert "zero child launches" not in text, f"Unexpected 8-cmd cap for {case_id} on {cmd!r}: {resp!r}"
        assert not _is_denied(resp), f"Unexpected deny for {case_id} on {cmd!r}: {resp!r}"


@pytest.mark.parametrize(
    "cmd",
    [
        "git -C /repo push origin refs/tags/v3.1.0",
        "git -C /repo push -u origin release/v3.1.0",
        'git -C "/tmp/my repo" push origin v3.1.0',
    ],
)
def test_cos_ops_allows_safe_git_global_option_pushes(cmd: str) -> None:
    assert guard._is_exempt_cos_ops_cmd(cmd) is True


def test_cos_ops_rejects_comment_only_and_evil_script_basename() -> None:
    assert guard._is_exempt_cos_ops_cmd("# just a comment") is False
    assert guard._is_exempt_cos_ops_cmd("   \n  # only comment") is False
    assert guard._is_exempt_cos_ops_cmd("python scripts/evil_org_bus.py") is False
    assert guard._is_exempt_cos_ops_cmd("python scripts/my_borax_stub_audit.py") is False


# ---------------------------------------------------------------------------
# 2. Negative controls
# ---------------------------------------------------------------------------


def test_l1_cos_still_denied_direct_edits_shell_write_and_swarm_add(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    target = ws_root / "src" / "app.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    art_dir = tmp_path / "art_cos_neg"
    cid = "cos-w4-neg"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role="chief_of_staff",
    )

    edit_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="edit_file",
            tool_input={"Path": str(target), "Target": "x = 1", "Replacement": "x = 2"},
        )
    )
    assert _is_denied(edit_resp), f"Expected edit_file denied for L1 CoS, got: {edit_resp!r}"

    write_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="write_file",
            tool_input={"Path": str(target), "Content": "x = 2\n"},
        )
    )
    assert _is_denied(write_resp), f"Expected write_file denied for L1 CoS, got: {write_resp!r}"

    shell_write_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": 'Set-Content src/app.py "x"'},
        )
    )
    assert _is_denied(shell_write_resp), f"Expected shell-write denied for L1 CoS, got: {shell_write_resp!r}"

    swarm_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="swarm",
            tool_input={"action": "add", "name": "rogue", "brief": "do work"},
        )
    )
    assert _is_denied(swarm_resp), f"Expected swarm add denied for L1 CoS, got: {swarm_resp!r}"


@pytest.mark.parametrize("cmd", FORBIDDEN_COS_PUSH_CMDS)
def test_l1_cos_rejects_forbidden_pushes(tmp_path: Path, cmd: str) -> None:
    assert guard._is_exempt_cos_ops_cmd(cmd) is False

    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art_cos_forbid"
    cid = f"cos-forbid-{abs(hash(cmd))}"
    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role="chief_of_staff",
    )

    resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": cmd},
        )
    )
    assert "[L1-EXEC GUARD]" in _resp_text(resp), f"Expected [L1-EXEC GUARD] for L1 CoS on {cmd!r}, got: {resp!r}"


def test_l1_cos_rejects_inline_python_and_counts_toward_cap(tmp_path: Path) -> None:
    cmd = 'python -c "print(1)"'
    assert guard._is_exempt_cos_ops_cmd(cmd) is False

    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art_cos_inline_py"
    cid = "cos-inline-py-cap"
    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role="chief_of_staff",
    )

    last_resp: dict[str, Any] = {}
    for _ in range(8):
        last_resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                tool_name="run_command",
                tool_input={"CommandLine": cmd},
            )
        )
    assert _is_hard_block(last_resp), f"Expected HARD BLOCK cap for L1 CoS inline python, got: {last_resp!r}"
    assert "zero child launches" in _resp_text(last_resp)


def test_non_cos_l1_still_triggers_exec_guard_and_8_cmd_cap(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art_non_cos"
    cid = "non-cos-l1"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role="coordinator",
    )

    exec_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": "gh pr merge 123 --squash"},
        )
    )
    assert "[L1-EXEC GUARD]" in _resp_text(exec_resp), f"Expected [L1-EXEC GUARD] on non-CoS L1, got: {exec_resp!r}"

    guard.reset_l1_execution_guard_state()
    cap_cid = f"{cid}-cap"
    cap_art_dir = tmp_path / "art_non_cos_cap"
    _mint_pcp_card(
        cap_art_dir,
        conversation_id=cap_cid,
        ws_root=ws_root,
        level="L1",
        role="coordinator",
    )
    last_resp: dict[str, Any] = {}
    for i in range(8):
        last_resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=cap_art_dir,
                conversation_id=cap_cid,
                tool_name="run_command",
                tool_input={"CommandLine": f"node -e 'console.log({i})'"},
            )
        )
    assert _is_hard_block(last_resp), f"Expected HARD BLOCK cap on non-CoS L1, got: {last_resp!r}"
    assert "zero child launches" in _resp_text(last_resp)


def test_l0_remains_locked_even_with_chief_of_staff_role(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    target = ws_root / "src" / "app.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    art_dir = tmp_path / "art_l0_cos"
    cid = "l0-cos"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L0",
        role="chief_of_staff",
    )

    ops_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level="L0",
            role="chief_of_staff",
            tool_name="run_command",
            tool_input={"CommandLine": "gh pr merge 123 --squash"},
        )
    )
    assert "[L0-OPS GUARD]" in _resp_text(ops_resp), f"Expected [L0-OPS GUARD] on L0 CoS, got: {ops_resp!r}"

    edit_resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level="L0",
            role="chief_of_staff",
            tool_name="edit_file",
            tool_input={"Path": str(target), "Target": "x = 1", "Replacement": "x = 2"},
        )
    )
    assert _is_denied(edit_resp), f"Expected direct edit blocked on L0 CoS, got: {edit_resp!r}"


@pytest.mark.parametrize("role", ["coordinator", "chief_of_staff"])
def test_l4_launch_still_hard_blocked(tmp_path: Path, role: str) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / f"art_l4_{role}"
    cid = f"l4-block-{role}"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role=role,
    )

    resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": "fractalpus bus launch-one --level L4 --role builder"},
        )
    )
    assert _is_denied(resp), f"Expected L4 launch denied for role={role}, got: {resp!r}"


@pytest.mark.parametrize(
    "card_dict",
    [
        {"role": "chief_of_staff", "level": "L1"},
        {"role": "coordinator", "composable_role": "chief_of_staff", "level": "L1"},
        {"role": "chief-of-staff", "level": "L1"},
    ],
)
def test_interactive_default_card_cannot_spoof_chief_of_staff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    card_dict: dict[str, Any],
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art_spoof"

    monkeypatch.setattr(
        guard.pcp_engine,
        "resolve_shift_card",
        lambda **_kw: (dict(card_dict), "interactive_default", None),
    )

    payload = _make_payload(
        ws_root=ws_root,
        artifact_dir=art_dir,
        conversation_id="spoof-cid",
        level="L1",
        tool_name="run_command",
        tool_input={"CommandLine": "gh pr merge 123 --squash"},
    )
    assert guard._resolve_is_chief_of_staff(payload, ws_root) is False

    resp = guard.handle_payload(payload)
    assert "[L1-EXEC GUARD]" in _resp_text(resp), f"Expected [L1-EXEC GUARD] against spoofed card, got: {resp!r}"

    guard.reset_l1_execution_guard_state()
    last_resp: dict[str, Any] = {}
    for i in range(8):
        last_resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id="spoof-cap-cid",
                level="L1",
                tool_name="run_command",
                tool_input={"CommandLine": f"node -e 'console.log({i})'"},
            )
        )
    assert _is_hard_block(last_resp), f"Expected 8-cmd cap against spoofed card, got: {last_resp!r}"


# ---------------------------------------------------------------------------
# 3. Config-driven sniper_max_files tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L1", "L2"])
@pytest.mark.parametrize("count", [6, 10])
def test_default_sniper_max_files_allows_6_and_10_files(tmp_path: Path, level: str, count: int) -> None:
    ws_root = tmp_path / "repo"
    art_dir = tmp_path / f"art_sniper_{level}_{count}"
    rel_files = [f"src/mod_{i}.py" for i in range(count)]
    for rel in rel_files:
        fp = ws_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("x = 1\n", encoding="utf-8")

    cid = f"sniper-default-{level}-{count}"
    for rel in rel_files:
        resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                level=level,
                role="sniper",
                tool_name="edit_file",
                tool_input={"Path": str(ws_root / rel), "Target": "x = 1", "Replacement": "x = 2"},
                extra={"sniper": True, "sniper_files": rel_files},
            )
        )
        assert not _is_denied(resp), f"Expected {level} sniper edit allowed for {rel} ({count}/10), got: {resp!r}"


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_default_sniper_max_files_blocks_11th_file(tmp_path: Path, level: str) -> None:
    ws_root = tmp_path / "repo"
    art_dir = tmp_path / f"art_sniper_{level}_11"
    rel_files = [f"src/mod_{i}.py" for i in range(11)]
    for rel in rel_files:
        fp = ws_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("x = 1\n", encoding="utf-8")

    cid = f"sniper-default-{level}-11"
    for rel in rel_files[:10]:
        resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                level=level,
                role="sniper",
                tool_name="edit_file",
                tool_input={"Path": str(ws_root / rel), "Target": "x = 1", "Replacement": "x = 2"},
                extra={"sniper": True, "sniper_files": rel_files},
            )
        )
        assert not _is_denied(resp), f"Expected first 10 files allowed for {level}, got: {resp!r}"

    resp_11 = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(ws_root / rel_files[10]), "Target": "x = 1", "Replacement": "x = 2"},
            extra={"sniper": True, "sniper_files": rel_files},
        )
    )
    assert _is_hard_block(resp_11), f"Expected 11th file HARD BLOCKED for {level}, got: {resp_11!r}"
    assert "11 > 10" in _resp_text(resp_11)


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_sniper_still_blocks_undeclared_and_legacy_governance(tmp_path: Path, level: str) -> None:
    ws_root = tmp_path / "repo"
    art_dir = tmp_path / f"art_sniper_guard_{level}"
    undeclared = ws_root / "src" / "other.py"
    undeclared.parent.mkdir(parents=True, exist_ok=True)
    undeclared.write_text("y = 1\n", encoding="utf-8")

    resp_undeclared = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=f"sniper-undec-{level}",
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(undeclared), "Target": "y = 1", "Replacement": "y = 2"},
            extra={"sniper": True, "sniper_files": ["src/allowed.py"]},
        )
    )
    assert _is_denied(resp_undeclared), f"Expected undeclared file denied for {level}, got: {resp_undeclared!r}"

    gov_file = ws_root / "hooks" / "fractal_topology_guard.py"
    gov_file.parent.mkdir(parents=True, exist_ok=True)
    gov_file.write_text("x = 1\n", encoding="utf-8")

    resp_gov = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=f"sniper-gov-{level}",
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(gov_file), "Target": "x = 1", "Replacement": "x = 2"},
            extra={"sniper": True},
        )
    )
    assert _is_denied(resp_gov), f"Expected legacy governance edit denied for {level}, got: {resp_gov!r}"


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_custom_sniper_max_files_3_allows_3_blocks_4(tmp_path: Path, level: str) -> None:
    ws_root = tmp_path / "repo"
    _write_ops_config(ws_root, {"sniper_max_files": 3})
    art_dir = tmp_path / f"art_sniper_custom_{level}"
    rel_files = [f"src/mod_{i}.py" for i in range(4)]
    for rel in rel_files:
        fp = ws_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("x = 1\n", encoding="utf-8")

    cid = f"sniper-custom-{level}"
    for rel in rel_files[:3]:
        resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                level=level,
                role="sniper",
                tool_name="edit_file",
                tool_input={"Path": str(ws_root / rel), "Target": "x = 1", "Replacement": "x = 2"},
                extra={"sniper": True, "sniper_files": rel_files},
            )
        )
        assert not _is_denied(resp), f"Expected file {rel} allowed under custom cap 3 ({level}), got: {resp!r}"

    resp_4 = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(ws_root / rel_files[3]), "Target": "x = 1", "Replacement": "x = 2"},
            extra={"sniper": True, "sniper_files": rel_files},
        )
    )
    assert _is_hard_block(resp_4), f"Expected 4th file HARD BLOCKED under custom cap 3 ({level}), got: {resp_4!r}"
    assert "4 > 3" in _resp_text(resp_4)


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_topology_sniper_max_files_overrides_adaptive_topology(tmp_path: Path, level: str) -> None:
    ws_root = tmp_path / "repo"
    _write_full_ops_config(
        ws_root,
        {
            "topology": {"sniper_max_files": 3},
            "adaptive_topology": {"sniper_max_files": 6},
        },
    )
    art_dir = tmp_path / f"art_sniper_prec_{level}"
    rel_files = [f"src/mod_{i}.py" for i in range(4)]
    for rel in rel_files:
        fp = ws_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("x = 1\n", encoding="utf-8")

    cid = f"sniper-prec-{level}"
    for rel in rel_files[:3]:
        resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                level=level,
                role="sniper",
                tool_name="edit_file",
                tool_input={"Path": str(ws_root / rel), "Target": "x = 1", "Replacement": "x = 2"},
                extra={"sniper": True, "sniper_files": rel_files},
            )
        )
        assert not _is_denied(resp), f"Expected file {rel} allowed under precedence cap 3 ({level}), got: {resp!r}"

    resp_4 = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(ws_root / rel_files[3]), "Target": "x = 1", "Replacement": "x = 2"},
            extra={"sniper": True, "sniper_files": rel_files},
        )
    )
    assert _is_hard_block(resp_4), f"Expected 4th file HARD BLOCKED under precedence cap 3 ({level}), got: {resp_4!r}"
    assert "4 > 3" in _resp_text(resp_4)


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_adaptive_topology_sniper_max_files_4_allows_4_blocks_5(tmp_path: Path, level: str) -> None:
    ws_root = tmp_path / "repo"
    _write_full_ops_config(ws_root, {"adaptive_topology": {"sniper_max_files": 4}})
    art_dir = tmp_path / f"art_sniper_adaptive_{level}"
    rel_files = [f"src/mod_{i}.py" for i in range(5)]
    for rel in rel_files:
        fp = ws_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("x = 1\n", encoding="utf-8")

    cid = f"sniper-adaptive-{level}"
    for rel in rel_files[:4]:
        resp = guard.handle_payload(
            _make_payload(
                ws_root=ws_root,
                artifact_dir=art_dir,
                conversation_id=cid,
                level=level,
                role="sniper",
                tool_name="edit_file",
                tool_input={"Path": str(ws_root / rel), "Target": "x = 1", "Replacement": "x = 2"},
                extra={"sniper": True, "sniper_files": rel_files},
            )
        )
        assert not _is_denied(resp), f"Expected file {rel} allowed under adaptive cap 4 ({level}), got: {resp!r}"

    resp_5 = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            level=level,
            role="sniper",
            tool_name="edit_file",
            tool_input={"Path": str(ws_root / rel_files[4]), "Target": "x = 1", "Replacement": "x = 2"},
            extra={"sniper": True, "sniper_files": rel_files},
        )
    )
    assert _is_hard_block(resp_5), f"Expected 5th file HARD BLOCKED under adaptive cap 4 ({level}), got: {resp_5!r}"
    assert "5 > 4" in _resp_text(resp_5)


def test_adaptive_topology_direct_l1_cos_ops_false_disables_exemption(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    _write_full_ops_config(ws_root, {"adaptive_topology": {"direct_l1_cos_ops": False}})
    art_dir = tmp_path / "art_cos_disabled"
    cid = "cos-w4-disabled"

    _mint_pcp_card(
        art_dir,
        conversation_id=cid,
        ws_root=ws_root,
        level="L1",
        role="chief_of_staff",
    )

    resp = guard.handle_payload(
        _make_payload(
            ws_root=ws_root,
            artifact_dir=art_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": "gh pr merge 123 --squash"},
        )
    )
    assert "[L1-EXEC GUARD]" in _resp_text(resp), (
        f"Expected [L1-EXEC GUARD] when direct_l1_cos_ops=false, got: {resp!r}"
    )


def test_velocity_tier_s_honors_default_and_custom_sniper_max_files(tmp_path: Path) -> None:
    # Default cap: 10 allowed, 11 blocked.
    ws_default = tmp_path / "repo_default"
    ws_default.mkdir(parents=True, exist_ok=True)
    art_default = tmp_path / "art_tier_s_default"
    files_10 = [f"src/f_{i}.py" for i in range(10)]
    files_11 = [f"src/f_{i}.py" for i in range(11)]

    resp_ok_10 = guard.handle_payload(
        _make_payload(
            ws_root=ws_default,
            artifact_dir=art_default,
            conversation_id="tier-s-def-10",
            level="L1",
            role="coordinator",
            tool_name="apply_patch",
            tool_input={"patch": _make_apply_patch(files_10)},
            extra={"tier": "S", "sniper": False, "owned_globs": files_10},
        )
    )
    assert not _is_denied(resp_ok_10), f"Expected tier S 10-file patch allowed by default, got: {resp_ok_10!r}"

    resp_block_11 = guard.handle_payload(
        _make_payload(
            ws_root=ws_default,
            artifact_dir=art_default,
            conversation_id="tier-s-def-11",
            level="L1",
            role="coordinator",
            tool_name="apply_patch",
            tool_input={"patch": _make_apply_patch(files_11)},
            extra={"tier": "S", "sniper": False, "owned_globs": files_11},
        )
    )
    assert _is_denied(resp_block_11), f"Expected tier S 11-file patch blocked by default, got: {resp_block_11!r}"

    # Custom cap 3: 3 allowed, 4 blocked.
    ws_custom = tmp_path / "repo_custom"
    _write_ops_config(ws_custom, {"sniper_max_files": 3})
    art_custom = tmp_path / "art_tier_s_custom"
    files_3 = [f"src/f_{i}.py" for i in range(3)]
    files_4 = [f"src/f_{i}.py" for i in range(4)]

    resp_ok_3 = guard.handle_payload(
        _make_payload(
            ws_root=ws_custom,
            artifact_dir=art_custom,
            conversation_id="tier-s-cus-3",
            level="L1",
            role="coordinator",
            tool_name="apply_patch",
            tool_input={"patch": _make_apply_patch(files_3)},
            extra={"tier": "S", "sniper": False, "owned_globs": files_3},
        )
    )
    assert not _is_denied(resp_ok_3), f"Expected tier S 3-file patch allowed with cap=3, got: {resp_ok_3!r}"

    resp_block_4 = guard.handle_payload(
        _make_payload(
            ws_root=ws_custom,
            artifact_dir=art_custom,
            conversation_id="tier-s-cus-4",
            level="L1",
            role="coordinator",
            tool_name="apply_patch",
            tool_input={"patch": _make_apply_patch(files_4)},
            extra={"tier": "S", "sniper": False, "owned_globs": files_4},
        )
    )
    assert _is_denied(resp_block_4), f"Expected tier S 4-file patch blocked with cap=3, got: {resp_block_4!r}"


# ---------------------------------------------------------------------------
# 4. Config & schema parity test
# ---------------------------------------------------------------------------


def test_config_and_schema_sniper_max_files_parity() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))

    # Preserves lockstep parity with config_loader._FALLBACK_DEFAULTS["topology"].
    assert "sniper_max_files" not in cfg["topology"]

    adaptive_cfg = cfg["adaptive_topology"]
    cfg_val = adaptive_cfg["sniper_max_files"]
    assert isinstance(adaptive_cfg["direct_l1_cos_ops"], bool)

    adaptive_schema = schema["properties"]["adaptive_topology"]
    assert adaptive_schema["type"] == "object"
    assert adaptive_schema["additionalProperties"] is False

    adaptive_sniper = adaptive_schema["properties"]["sniper_max_files"]
    assert adaptive_sniper["type"] == "integer"
    assert adaptive_sniper["minimum"] == 1
    assert type(cfg_val) is int and cfg_val >= adaptive_sniper["minimum"]
    assert type(adaptive_sniper["default"]) is int and adaptive_sniper["default"] >= adaptive_sniper["minimum"]

    adaptive_cos_ops = adaptive_schema["properties"]["direct_l1_cos_ops"]
    assert adaptive_cos_ops["type"] == "boolean"
    assert isinstance(adaptive_cos_ops["default"], bool)

    topo_schema = schema["properties"]["topology"]
    assert topo_schema["additionalProperties"] is False

    prop = topo_schema["properties"]["sniper_max_files"]
    assert prop["type"] == "integer"
    assert prop["minimum"] == 1
    assert prop["default"] == 10
