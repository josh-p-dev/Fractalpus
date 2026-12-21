"""Wave 28-B tests: declared L1 sniper guard scoping and HOLLOW_TELEPHONE_CHAIN exemptions."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK_PATH = _REPO_ROOT / "hooks" / "fractal_topology_guard.py"


def _load_guard():
    return load_sibling_module(
        "fractal_topology_guard",
        base_dir=_HOOK_PATH.parent,
        cache_name="fractal_topology_guard_w28b",
    )


def _import_org_vitals():
    scripts_dir = str(_REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import org_vitals  # type: ignore

    return org_vitals


@pytest.fixture()
def guard():
    mod = _load_guard()
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()
    yield mod
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()


def _base_payload(
    tmp_path: Path,
    *,
    level: str,
    tool_name: str,
    tool_input: dict[str, Any],
    sniper: bool | None = None,
    sniper_files: list[str] | None = None,
    conversation_id: str = "conv-w28b",
) -> dict[str, Any]:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "level": level,
        "role": "sniper" if sniper else "executor",
        "workspaceRoots": [str(tmp_path)],
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(art_dir),
        "conversationId": conversation_id,
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    if sniper is not None:
        payload["sniper"] = sniper
    if sniper_files is not None:
        payload["sniper_files"] = sniper_files
    return payload


def _is_denied(resp: dict[str, Any]) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("terminationBehavior") == "terminate":
        return True
    if resp.get("permissionDecision") == "deny":
        return True
    hook_out = resp.get("hookSpecificOutput")
    if isinstance(hook_out, dict) and hook_out.get("permissionDecision") == "deny":
        return True
    msg = json.dumps(resp)
    return "HARD BLOCK" in msg or "deny" in msg.lower() and "permissionDecision" in msg


def _resp_text(resp: dict[str, Any]) -> str:
    return json.dumps(resp)


# ---------------------------------------------------------------------------
# 1. Declared L1 sniper WITH sniper_files
# ---------------------------------------------------------------------------


def test_declared_l1_sniper_can_edit_declared_file(guard, tmp_path: Path) -> None:
    target = tmp_path / "src" / "widget.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    payload = _base_payload(
        tmp_path,
        level="L1",
        sniper=True,
        sniper_files=["src/widget.py"],
        tool_name="edit_file",
        tool_input={"Path": str(target), "Target": "x = 1", "Replacement": "x = 2"},
    )
    resp = guard.handle_payload(payload)
    assert not _is_denied(resp), f"Expected declared sniper edit to be allowed, got: {resp!r}"


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests/test_widget.py",
        'git commit -m "fix(widget): hotfix"',
        "git push -u origin fix/widget",
    ],
)
def test_declared_l1_sniper_skips_l1_exec_guard(guard, tmp_path: Path, cmd: str) -> None:
    payload = _base_payload(
        tmp_path,
        level="L1",
        sniper=True,
        sniper_files=["src/widget.py"],
        tool_name="run_command",
        tool_input={"CommandLine": cmd},
    )
    resp = guard.handle_payload(payload)
    assert not _is_denied(resp), f"Expected sniper cmd allowed: {cmd!r}, got: {resp!r}"
    assert "[L1-EXEC GUARD]" not in _resp_text(resp)


def test_declared_l1_sniper_bypasses_8_shell_command_cap(guard, tmp_path: Path) -> None:
    for i in range(10):
        payload = _base_payload(
            tmp_path,
            level="L1",
            sniper=True,
            sniper_files=["src/widget.py"],
            conversation_id="conv-sniper-cap",
            tool_name="run_command",
            tool_input={"CommandLine": f"echo step-{i}"},
        )
        resp = guard.handle_payload(payload)
        assert not _is_denied(resp), f"Expected step {i} allowed for declared sniper, got: {resp!r}"
        assert "zero child launches" not in _resp_text(resp)


def test_declared_l1_sniper_can_write_declared_file_via_shell(guard, tmp_path: Path) -> None:
    payload = _base_payload(
        tmp_path,
        level="L1",
        sniper=True,
        sniper_files=["src/widget.py"],
        tool_name="run_command",
        tool_input={"CommandLine": 'Set-Content src/widget.py "x = 2"'},
    )
    resp = guard.handle_payload(payload)
    assert not _is_denied(resp), f"Expected shell write to declared sniper file allowed, got: {resp!r}"


# ---------------------------------------------------------------------------
# 2. Declared L1 sniper HARD-BLOCKED on undeclared files
# ---------------------------------------------------------------------------


def test_declared_l1_sniper_blocked_from_undeclared_edit(guard, tmp_path: Path) -> None:
    other = tmp_path / "src" / "other.py"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("y = 1\n", encoding="utf-8")

    payload = _base_payload(
        tmp_path,
        level="L1",
        sniper=True,
        sniper_files=["src/widget.py"],
        tool_name="edit_file",
        tool_input={"Path": str(other), "Target": "y = 1", "Replacement": "y = 2"},
    )
    resp = guard.handle_payload(payload)
    assert _is_denied(resp), f"Expected undeclared sniper edit to be blocked, got: {resp!r}"


def test_declared_l1_sniper_blocked_from_undeclared_shell_write(guard, tmp_path: Path) -> None:
    payload = _base_payload(
        tmp_path,
        level="L1",
        sniper=True,
        sniper_files=["src/widget.py"],
        tool_name="run_command",
        tool_input={"CommandLine": 'Set-Content src/other.py "y = 2"'},
    )
    resp = guard.handle_payload(payload)
    assert _is_denied(resp), f"Expected undeclared sniper shell write to be blocked, got: {resp!r}"


# ---------------------------------------------------------------------------
# 3. Legacy unsized L1/L2 sniper (no sniper_files) blocked on critical governance paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L1", "L2"])
@pytest.mark.parametrize(
    "rel_path",
    [
        "hooks/fractal_topology_guard.py",
        "fractalpus.config.json",
    ],
)
def test_legacy_unsized_sniper_blocked_on_critical_governance_files(
    guard, tmp_path: Path, level: str, rel_path: str
) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}\n" if rel_path.endswith(".json") else "x = 1\n", encoding="utf-8")

    payload = _base_payload(
        tmp_path,
        level=level,
        sniper=True,
        sniper_files=None,
        tool_name="edit_file",
        tool_input={"Path": str(target), "Target": "{}", "Replacement": "{}"},
    )
    resp = guard.handle_payload(payload)
    assert _is_denied(resp), f"Expected legacy unsized {level} sniper blocked on {rel_path}, got: {resp!r}"


# ---------------------------------------------------------------------------
# 4. Non-sniper L1 remains 100% locked
# ---------------------------------------------------------------------------


def test_non_sniper_l1_remains_locked(guard, tmp_path: Path) -> None:
    target = tmp_path / "src" / "widget.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    # Direct edit blocked
    edit_resp = guard.handle_payload(
        _base_payload(
            tmp_path,
            level="L1",
            sniper=False,
            tool_name="edit_file",
            tool_input={"Path": str(target), "Target": "x = 1", "Replacement": "x = 2"},
        )
    )
    assert _is_denied(edit_resp), f"Expected non-sniper L1 edit blocked, got: {edit_resp!r}"

    # [L1-EXEC GUARD] active on git commit
    exec_resp = guard.handle_payload(
        _base_payload(
            tmp_path,
            level="L1",
            sniper=False,
            conversation_id="conv-l1-exec",
            tool_name="run_command",
            tool_input={"CommandLine": 'git commit -m "bad"'},
        )
    )
    assert "[L1-EXEC GUARD]" in _resp_text(exec_resp), f"Expected [L1-EXEC GUARD], got: {exec_resp!r}"

    # Shell file-write blocked
    write_resp = guard.handle_payload(
        _base_payload(
            tmp_path,
            level="L1",
            sniper=False,
            conversation_id="conv-l1-write",
            tool_name="run_command",
            tool_input={"CommandLine": 'Set-Content src/widget.py "x = 2"'},
        )
    )
    assert _is_denied(write_resp), f"Expected non-sniper L1 shell write blocked, got: {write_resp!r}"

    # 8-shell-command cap active
    cap_denied = False
    for i in range(9):
        cap_resp = guard.handle_payload(
            _base_payload(
                tmp_path,
                level="L1",
                sniper=False,
                conversation_id="conv-l1-cap",
                tool_name="run_command",
                tool_input={"CommandLine": f'python -c "print({i})"'},
            )
        )
        if _is_denied(cap_resp) and "zero child launches" in _resp_text(cap_resp):
            cap_denied = True
            break
    assert cap_denied, "Expected non-sniper L1 to hit the 8-shell-command cap"


# ---------------------------------------------------------------------------
# 5. HOLLOW_TELEPHONE_CHAIN exemptions & true hollow chain detection
# ---------------------------------------------------------------------------


def _write_shift_cards(shifts_dir: Path, cards: list[tuple[str, dict[str, Any]]]) -> None:
    for rel, payload in cards:
        p = shifts_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload), encoding="utf-8")


def test_hollow_telephone_chain_fires_for_1x1x1_chief_of_staff_and_single_subagent(
    tmp_path: Path,
) -> None:
    org_vitals = _import_org_vitals()
    shifts_dir = tmp_path / ".ops" / "active_shifts"
    _write_shift_cards(
        shifts_dir,
        [
            (
                "l1_cos/pcp_card.json",
                {
                    "slot": "l1_cos",
                    "level": "L1",
                    "role": "chief_of_staff",
                    "conversation_id": "cos-l1",
                    "status": "launched",
                },
            ),
            (
                "l2_cos/pcp_card.json",
                {
                    "slot": "l2_cos",
                    "level": "L2",
                    "role": "chief_of_staff",
                    "conversation_id": "cos-l2",
                    "parent_conversation_id": "cos-l1",
                    "status": "launched",
                },
            ),
            (
                "l3_cos/pcp_card.json",
                {
                    "slot": "l3_cos",
                    "level": "L3",
                    "role": "chief_of_staff",
                    "conversation_id": "cos-l3",
                    "parent_conversation_id": "cos-l2",
                    "status": "completed",
                    "l3_subagents_count": 1,
                    "files_changed": 1,
                },
            ),
        ],
    )
    res, alarms = org_vitals._check_topology_parallelism(repo_root=tmp_path, shifts_dir=shifts_dir)
    assert res["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 1
    assert "HOLLOW_TELEPHONE_CHAIN" in [a["code"] for a in alarms]


def test_hollow_telephone_chain_exempts_parallel_leaf_fanout(tmp_path: Path) -> None:
    org_vitals = _import_org_vitals()

    # Strict-topology single-PR L1 -> L2 -> L3 with real parallel fanout (l3_subagents_count >= 2)
    shifts_a = tmp_path / "case_a"
    _write_shift_cards(
        shifts_a,
        [
            ("l1/pcp_card.json", {"slot": "l1", "level": "L1", "conversation_id": "a-l1", "status": "launched"}),
            (
                "l2/pcp_card.json",
                {
                    "slot": "l2",
                    "level": "L2",
                    "conversation_id": "a-l2",
                    "parent_conversation_id": "a-l1",
                    "status": "launched",
                },
            ),
            (
                "l3/pcp_card.json",
                {
                    "slot": "l3",
                    "level": "L3",
                    "conversation_id": "a-l3",
                    "parent_conversation_id": "a-l2",
                    "status": "completed",
                    "l3_subagents_count": 2,
                    "files_changed": 2,
                },
            ),
        ],
    )
    res_a, alarms_a = org_vitals._check_topology_parallelism(repo_root=tmp_path, shifts_dir=shifts_a)
    assert res_a["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 0
    assert "HOLLOW_TELEPHONE_CHAIN" not in [a["code"] for a in alarms_a]


def test_hollow_telephone_chain_still_fires_for_true_hollow_chain(tmp_path: Path) -> None:
    org_vitals = _import_org_vitals()
    shifts_dir = tmp_path / "hollow"
    _write_shift_cards(
        shifts_dir,
        [
            ("l1/pcp_card.json", {"slot": "l1", "level": "L1", "conversation_id": "h-l1", "status": "launched"}),
            (
                "l2/pcp_card.json",
                {
                    "slot": "l2",
                    "level": "L2",
                    "conversation_id": "h-l2",
                    "parent_conversation_id": "h-l1",
                    "status": "completed",
                },
            ),
            (
                "l3/pcp_card.json",
                {
                    "slot": "l3",
                    "level": "L3",
                    "conversation_id": "h-l3",
                    "parent_conversation_id": "h-l2",
                    "status": "completed",
                    "l3_subagents_count": 0,
                },
            ),
        ],
    )
    res, alarms = org_vitals._check_topology_parallelism(repo_root=tmp_path, shifts_dir=shifts_dir)
    assert res["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 1
    assert "HOLLOW_TELEPHONE_CHAIN" in [a["code"] for a in alarms]
