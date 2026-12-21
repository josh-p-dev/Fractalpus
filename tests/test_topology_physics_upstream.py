"""Comprehensive unit tests for upstream tier-physics topology guards (W13.5)."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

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

_HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "fractal_topology_guard.py"


def _load_guard():
    return load_sibling_module(
        "fractal_topology_guard",
        base_dir=_HOOK_PATH.parent,
        cache_name="fractal_topology_guard_w13_5",
    )


@pytest.fixture()
def guard():
    mod = _load_guard()
    mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()
    yield mod
    mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()


def _write_ops_config(repo: Path, topology: dict[str, Any]) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": topology}),
        encoding="utf-8",
    )


def _cmd_payload(
    tmp_path: Path,
    art_dir: Path,
    level: str,
    cmd: str,
    *,
    conv_id: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cwd": str(tmp_path),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
    }
    if conv_id is not None:
        payload["conversationId"] = conv_id
    payload.update(extra)
    return payload


def _edit_payload(
    tmp_path: Path,
    art_dir: Path,
    level: str,
    rel_path: str,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cwd": str(tmp_path),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / rel_path)}},
    }
    payload.update(extra)
    return payload


def _subagent_payload(
    tmp_path: Path,
    art_dir: Path,
    level: str,
    args: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cwd": str(tmp_path),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "invoke_subagent", "args": args},
    }
    payload.update(extra)
    return payload


def _extract_messages(res: dict[str, Any]) -> str:
    parts: list[str] = []
    for step in res.get("injectSteps") or []:
        if isinstance(step, dict):
            sm = step.get("systemMessage")
            if isinstance(sm, dict) and sm.get("systemMessage"):
                parts.append(str(sm["systemMessage"]))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Requirement 1: Exact Tier-Adjacency Launch Physics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller_level", ["L0", "L1", "L2", "L3", "worker"])
@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus bus launch-one --level L4 --prompt go",
        "fractalpus bus launch-one --level L5 --prompt go",
        "python scripts/org_bus.py launch --level L4 --manifest m.json",
    ],
)
def test_req1_l4_plus_hard_blocked_at_all_levels(guard, tmp_path: Path, caller_level: str, cmd: str) -> None:
    hit = guard._detect_illegal_tier_launch(caller_level, cmd)
    assert hit is not None, (caller_level, cmd)
    _code, reason = hit
    assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in reason

    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / f"art_{caller_level}", caller_level, cmd))
    assert res.get("decision") == "deny", (caller_level, cmd, res)
    assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in res.get("reason", "")


@pytest.mark.parametrize(
    ("cmd", "expected_allow"),
    [
        ("fractalpus bus launch-one --level L1 --prompt go", True),
        ("fractalpus bus launch-one --level L0 --prompt go", True),
        ("fractalpus bus launch-one --level L2 --prompt go", False),
        ("fractalpus bus launch-one --level L3 --prompt go", False),
        ("python scripts/org_bus.py launch --level L2 --manifest m.json", False),
        ("python scripts/org_bus.py launch --level L3 --manifest m.json", False),
    ],
)
def test_req1_l0_tier_adjacency(guard, tmp_path: Path, cmd: str, expected_allow: bool) -> None:
    hit = guard._detect_illegal_tier_launch("L0", cmd)
    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / "art_l0_adj", "L0", cmd))
    if expected_allow:
        assert hit is None, (cmd, hit)
        assert res.get("decision") != "deny", (cmd, res)
    else:
        assert hit is not None, cmd
        assert res.get("decision") == "deny", (cmd, res)


@pytest.mark.parametrize(
    ("cmd", "expected_allow"),
    [
        ("fractalpus bus launch-one --level L2 --prompt go", True),
        ("fractalpus bus launch-sniper --prompt go", True),
        ("fractalpus bus launch-one --level L1 --rotate-shift --prompt go", True),
        ("fractalpus bus launch-one --level L1 rotate-shift --prompt go", True),
        ("fractalpus bus launch-one --level L0 --prompt go", False),
        ("fractalpus bus launch-one --level L3 --prompt go", False),
        ("fractalpus bus launch-one --level L1 --prompt go", False),
    ],
)
def test_req1_l1_tier_adjacency(guard, tmp_path: Path, cmd: str, expected_allow: bool) -> None:
    hit = guard._detect_illegal_tier_launch("L1", cmd)
    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / "art_l1_adj", "L1", cmd))
    if expected_allow:
        assert hit is None, (cmd, hit)
        assert res.get("decision") != "deny", (cmd, res)
    else:
        assert hit is not None, cmd
        assert res.get("decision") == "deny", (cmd, res)


@pytest.mark.parametrize(
    ("cmd", "expected_allow"),
    [
        ("fractalpus bus launch-one --level L3 --prompt go", True),
        ("fractalpus bus launch-sniper --prompt go", True),
        ("fractalpus bus launch-one --level L2 --rotate-shift --prompt go", True),
        ("fractalpus bus launch-one --level L2 rotate-shift --prompt go", True),
        ("fractalpus bus launch-one --level L0 --prompt go", False),
        ("fractalpus bus launch-one --level L1 --prompt go", False),
        ("fractalpus bus launch-one --level L2 --prompt go", False),
    ],
)
def test_req1_l2_tier_adjacency(guard, tmp_path: Path, cmd: str, expected_allow: bool) -> None:
    hit = guard._detect_illegal_tier_launch("L2", cmd)
    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / "art_l2_adj", "L2", cmd))
    if expected_allow:
        assert hit is None, (cmd, hit)
        assert res.get("decision") != "deny", (cmd, res)
    else:
        assert hit is not None, cmd
        assert res.get("decision") == "deny", (cmd, res)


@pytest.mark.parametrize("caller_level", ["L3", "worker"])
@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus bus launch --manifest m.json",
        "fractalpus bus launch-one --prompt go",
        "fractalpus bus launch-sniper --prompt go",
        "python scripts/org_bus.py launch --manifest m.json",
        "python scripts/org_bus.py launch-one --prompt go",
        "python scripts/org_bus.py launch-sniper --prompt go",
    ],
)
def test_req1_l3_and_worker_cannot_call_bus_launch(guard, tmp_path: Path, caller_level: str, cmd: str) -> None:
    hit = guard._detect_illegal_tier_launch(caller_level, cmd)
    assert hit is not None, (caller_level, cmd)
    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / f"art_{caller_level}_bus", caller_level, cmd))
    assert res.get("decision") == "deny", (caller_level, cmd, res)


@pytest.mark.parametrize(
    ("caller_level", "cmd"),
    [
        ("L0", '$lvl = "L3"; fractalpus bus launch-one --level $lvl --prompt go'),
        ("L0", '$a = @("--level", "L2"); fractalpus bus launch-one @a --prompt go'),
        ("L1", '$lvl = "L3"; python scripts/org_bus.py launch-one --level $lvl'),
        ("L2", '$lvl = "L1"; fractalpus bus launch-one --level $lvl'),
    ],
)
def test_req1_powershell_variable_indirection_caught(guard, tmp_path: Path, caller_level: str, cmd: str) -> None:
    hit = guard._detect_illegal_tier_launch(caller_level, cmd)
    assert hit is not None, (caller_level, cmd)
    res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / "art_ps_ind", caller_level, cmd))
    assert res.get("decision") == "deny", (caller_level, cmd, res)


@pytest.mark.parametrize(
    "cmd",
    [
        "# fractalpus bus launch-one --level L4",
        "pytest -k 'fractalpus bus launch-one --level L4'",
        "python -m pytest tests/test_x.py -k launch-one",
        'rg "fractalpus bus launch-one --level L3" hooks/',
        'Select-String -Pattern "launch-one --level L4" hooks/fractal_topology_guard.py',
        'Write-Host "fractalpus bus launch-one --level L3"',
        'Set-Content .ops/note.txt "fractalpus bus launch-one --level L4"',
        'echo "fractalpus bus launch-one --level L3"',
    ],
)
def test_req1_benign_non_exec_segments_no_false_positive(guard, cmd: str) -> None:
    for lvl in ("L0", "L1", "L2", "L3", "worker"):
        assert guard._detect_illegal_tier_launch(lvl, cmd) is None, (lvl, cmd)


# ---------------------------------------------------------------------------
# Requirement 2: invoke_subagent(TypeName="self") Bypass & L2 Strict Unlock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller_level", ["L0", "L1", "L2"])
@pytest.mark.parametrize("key", ["TypeName", "type_name", "typeName", "subagent_type"])
@pytest.mark.parametrize("bad_type", ["self", "coordinator", "builder"])
def test_req2_coordinator_invoke_subagent_non_allowlisted_denied(
    guard,
    tmp_path: Path,
    caller_level: str,
    key: str,
    bad_type: str,
) -> None:
    res = guard.handle_payload(
        _subagent_payload(tmp_path, tmp_path / f"art_{caller_level}_sub_bad", caller_level, {key: bad_type})
    )
    assert res.get("decision") == "deny", (caller_level, key, bad_type, res)


@pytest.mark.parametrize("caller_level", ["L0", "L1", "L2"])
@pytest.mark.parametrize("good_type", ["research", "browser", "image-generator"])
def test_req2_coordinator_invoke_subagent_allowlisted_allowed(
    guard,
    tmp_path: Path,
    caller_level: str,
    good_type: str,
) -> None:
    res = guard.handle_payload(
        _subagent_payload(tmp_path, tmp_path / f"art_{caller_level}_sub_ok", caller_level, {"TypeName": good_type})
    )
    assert res.get("decision") != "deny", (caller_level, good_type, res)


@pytest.mark.parametrize("caller_level", ["L3", "worker"])
def test_req2_l3_and_worker_allowed_invoke_subagent_self(guard, tmp_path: Path, caller_level: str) -> None:
    res = guard.handle_payload(
        _subagent_payload(tmp_path, tmp_path / f"art_{caller_level}_sub_self", caller_level, {"TypeName": "self"})
    )
    assert res.get("decision") != "deny", (caller_level, res)


def test_req2_is_l3_delegation_call_strict_vs_nudge(guard) -> None:
    # Strict mode: invoke_subagent and swarm:add do NOT count as L3 delegations
    assert guard._is_l3_delegation_call("invoke_subagent", {"Role": "impl"}, l2_enforce_mode="strict") == (False, False)
    assert guard._is_l3_delegation_call(
        "swarm", {"action": "add", "name": "w1", "brief": "do"}, l2_enforce_mode="strict"
    ) == (False, False)

    # Strict mode: bus launch-one --level L3 DOES count
    is_l3, is_batch = guard._is_l3_delegation_call(
        "run_command",
        {"CommandLine": "fractalpus bus launch-one --level L3 --prompt go"},
        l2_enforce_mode="strict",
    )
    assert is_l3 is True
    assert is_batch is False

    # Nudge mode preserves backward compatibility for swarm:add / invoke_subagent
    is_l3_nudge_sub, _ = guard._is_l3_delegation_call("invoke_subagent", {"Role": "impl"}, l2_enforce_mode="nudge")
    is_l3_nudge_swm, _ = guard._is_l3_delegation_call(
        "swarm", {"action": "add", "name": "w1", "brief": "do"}, l2_enforce_mode="nudge"
    )
    assert is_l3_nudge_sub is True
    assert is_l3_nudge_swm is True


def test_req2_l2_strict_mode_subagent_does_not_unlock_direct_edits(guard, tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2})
    art = tmp_path / "art_l2_strict_unlock"

    # Read-only allowlisted subagent is allowed to run, but must NOT unlock L2 direct edits
    sub_res = guard.handle_payload(_subagent_payload(tmp_path, art, "L2", {"TypeName": "research"}))
    assert sub_res.get("decision") != "deny", sub_res

    # 1st direct edit allowed; 2nd denied because subagent did NOT unlock delegation
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L2", "src/a.py")).get("decision") == "allow"
    edit_blocked = guard.handle_payload(_edit_payload(tmp_path, art, "L2", "src/b.py"))
    assert edit_blocked.get("decision") == "deny", edit_blocked

    # Legal bus launch-one --level L3 unlocks delegation; verify state incremented
    bus_res = guard.handle_payload(
        _cmd_payload(tmp_path, art, "L2", "fractalpus bus launch-one --level L3 --prompt go")
    )
    assert bus_res.get("decision") != "deny", bus_res
    assert guard._load_l2_state({"artifactDirectoryPath": str(art), "cwd": str(tmp_path)})["l3_delegations"] >= 1


# ---------------------------------------------------------------------------
# Requirement 3: L1 Exec Guard, Shell File-Write Bypass, Unbranched Cap, Fan-Out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests/test_foo.py",
        "python -m pytest tests/test_foo.py",
        "git commit -m 'msg'",
        "git push origin feat/x",
        "gh pr merge 12 --squash",
        "python scripts/merge_train.py --dry-run",
        "fractalpus train status",
        "python scripts/invoke_astra_portable.py --help",
        "while true; do sleep 5; done",
        "for i in 1 2 3; do Start-Sleep 2; done",
    ],
)
def test_req3_l1_execution_guard_whisper_yell_block(guard, tmp_path: Path, cmd: str) -> None:
    state_path = tmp_path / "l1_state.json"

    d1 = guard.l1_execution_guard_decision(cmd, session_id="l1s", state_path=state_path)
    assert d1["level"] == "whisper"
    assert d1["count"] == 1
    assert d1["block"] is False

    d2 = guard.l1_execution_guard_decision(cmd, session_id="l1s", state_path=state_path)
    assert d2["level"] == "yell"
    assert d2["count"] == 2
    assert d2["block"] is False

    d3 = guard.l1_execution_guard_decision(cmd, session_id="l1s", state_path=state_path)
    assert d3["level"] == "block"
    assert d3["count"] == 3
    assert d3["block"] is True


@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus bus launch --manifest m.json",
        "fractalpus bus launch-one --level L2 --prompt go",
        "fractalpus bus status",
        "fractalpus bus watch",
        "fractalpus bus validate m.json",
        "fractalpus bus retire --archive --slot s1",
    ],
)
def test_req3_bus_commands_exempt_from_l1_guard_and_unbranched_cap(guard, tmp_path: Path, cmd: str) -> None:
    state_path = tmp_path / "l1_exempt.json"
    for _ in range(4):
        dec = guard.l1_execution_guard_decision(cmd, session_id="exempt", state_path=state_path)
        assert dec["level"] == "allow"
        assert dec["block"] is False

    art = tmp_path / "art_exempt_cap"
    for _ in range(10):
        res = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", cmd))
        assert res.get("decision") != "deny", (cmd, res)


@pytest.mark.parametrize("caller_level", ["L1", "L2"])
def test_req3_unbranched_cmd_steps_cap_enforced_and_reset_by_child_launch(
    guard, tmp_path: Path, caller_level: str
) -> None:
    art = tmp_path / f"art_cap_{caller_level}"
    benign = 'python -c "print(1)"' if caller_level == "L1" else "git status -sb"

    for i in range(7):
        res = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, benign))
        assert res.get("decision") != "deny", (caller_level, i + 1, res)

    eighth = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, benign))
    assert eighth.get("decision") == "deny", (caller_level, eighth)

    # Legal child launch is allowed even after hitting the cap, and unlocks subsequent cmds
    child_lvl = "L2" if caller_level == "L1" else "L3"
    launch_res = guard.handle_payload(
        _cmd_payload(tmp_path, art, caller_level, f"fractalpus bus launch-one --level {child_lvl} --prompt go")
    )
    assert launch_res.get("decision") != "deny", (caller_level, launch_res)

    after_launch = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, benign))
    assert after_launch.get("decision") != "deny", (caller_level, after_launch)


def test_req3_sniper_l2_exempt_from_unbranched_cmd_cap(guard, tmp_path: Path) -> None:
    art = tmp_path / "art_sniper_cap"
    for i in range(10):
        res = guard.handle_payload(_cmd_payload(tmp_path, art, "L2", "git status -sb", sniper=True))
        assert res.get("decision") != "deny", (i + 1, res)


@pytest.mark.parametrize(
    ("caller_level", "child_lvl"),
    [("L0", "L1"), ("L1", "L2"), ("L2", "L3")],
)
def test_req3_anti_serial_fanout_guard_warns_without_blocking(
    guard, tmp_path: Path, caller_level: str, child_lvl: str
) -> None:
    art = tmp_path / f"art_serial_{caller_level}"
    cmd = f"fractalpus bus launch-one --level {child_lvl} --prompt go"

    r1 = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, cmd))
    assert r1.get("decision") != "deny", r1

    r2 = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, cmd))
    assert r2.get("decision") != "deny", r2
    assert "[ANTI-SERIAL FAN-OUT GUARD]" in _extract_messages(r2)


@pytest.mark.parametrize(
    "cmd",
    [
        "Set-Content src/app.py 'print(1)'",
        "Add-Content src/app.py 'print(2)'",
        "Out-File -FilePath src/app.py -InputObject 'x'",
        "New-Item -Path src/app.py -Value 'x'",
        "echo hi > src/app.py",
        "echo hi >> src/app.py",
        "echo hi | tee src/app.py",
        "cat <<EOF > src/app.py\nprint(1)\nEOF",
        """python -c "open('src/app.py', 'w').write('x')" """,
        """python -c "from pathlib import Path; Path('src/app.py').write_text('x')" """,
    ],
)
@pytest.mark.parametrize("caller_level", ["L0", "L1", "L2"])
def test_req3_shell_file_write_bypass_denied_on_product_files(
    guard, tmp_path: Path, caller_level: str, cmd: str
) -> None:
    if caller_level == "L2":
        _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / f"art_shw_{caller_level}"
    res = guard.handle_payload(_cmd_payload(tmp_path, art, caller_level, cmd))
    assert res.get("decision") == "deny", (caller_level, cmd, res)


@pytest.mark.parametrize(
    "cmd",
    [
        "echo ok > /dev/null",
        "echo ok > $null",
        "git status 2>&1",
        "Set-Content .ops/notes.md 'ok'",
        "Set-Content deliverable.md 'ok'",
        "Set-Content DONE.json '{}'",
    ],
)
def test_req3_shell_file_write_allows_null_and_metadata_paths(guard, tmp_path: Path, cmd: str) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    for lvl in ("L0", "L1", "L2"):
        res = guard.handle_payload(_cmd_payload(tmp_path, tmp_path / f"art_shw_ok_{lvl}", lvl, cmd))
        assert res.get("decision") != "deny", (lvl, cmd, res)


# ---------------------------------------------------------------------------
# Requirement 4: Mode A L3 Multi-File Solo-Builder Physics
# ---------------------------------------------------------------------------


def test_req4_l3_solo_builder_2_files_ok_reedit_ok_3rd_denied(guard, tmp_path: Path) -> None:
    art = tmp_path / "art_l3_solo"

    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/one.py")).get("decision") == "allow"
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/two.py")).get("decision") == "allow"

    # Re-editing file #1 and file #2 must stay allowed
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/one.py")).get("decision") == "allow"
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/two.py")).get("decision") == "allow"

    # 3rd distinct product file with 0 subagent spawns -> HARD DENY
    third = guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/three.py"))
    assert third.get("decision") == "deny", third


@pytest.mark.parametrize(
    "spawn_tool",
    [
        ("swarm", {"action": "add", "name": "helper", "brief": "do part", "workspace": "inherit"}),
        ("invoke_subagent", {"TypeName": "self", "Role": "helper"}),
    ],
)
def test_req4_l3_3rd_file_allowed_after_subagent_spawn(guard, tmp_path: Path, spawn_tool: tuple[str, dict]) -> None:
    art = tmp_path / f"art_l3_spawn_{spawn_tool[0]}"

    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/one.py")).get("decision") == "allow"
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/two.py")).get("decision") == "allow"

    t_name, t_args = spawn_tool
    spawn_res = guard.handle_payload(
        {
            "cwd": str(tmp_path),
            "level": "L3",
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": t_name, "args": t_args},
        }
    )
    assert spawn_res.get("decision") != "deny", spawn_res

    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/three.py")).get("decision") == "allow"
    assert guard.handle_payload(_edit_payload(tmp_path, art, "L3", "src/four.py")).get("decision") == "allow"


def test_req4_worker_can_edit_3_plus_distinct_files(guard, tmp_path: Path) -> None:
    art = tmp_path / "art_worker_multi"
    for name in ("src/a.py", "src/b.py", "src/c.py", "src/d.py"):
        assert guard.handle_payload(_edit_payload(tmp_path, art, "worker", name)).get("decision") == "allow", name


# ---------------------------------------------------------------------------
# Requirement 5: Cold-Start Race Fix in resolve_caller_level
# ---------------------------------------------------------------------------


def test_req5_cold_start_retry_picks_up_late_shift_card(guard, tmp_path: Path) -> None:
    calls = {"n": 0}

    def fake_resolve_shift_card(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"source": "interactive_default"}
        return {"source": "shift_card", "level": "L2"}

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "conv-race-0",
        "invocationNum": 0,
    }
    with patch.object(guard.pcp_engine, "resolve_shift_card", side_effect=fake_resolve_shift_card), patch.object(
        time, "sleep"
    ) as mock_sleep:
        lvl = guard.resolve_caller_level(payload, tmp_path)

    assert lvl == "L2"
    assert calls["n"] == 2
    mock_sleep.assert_called_once_with(0.04)


@pytest.mark.parametrize(
    ("sep", "expected"),
    [
        ("—", "L1"),
        ("â€”", "L2"),
        ("–", "L3"),
        ("--", "L1"),
        ("-", "L2"),
    ],
)
def test_req5_prompt_level_contract_fallback_variants(guard, tmp_path: Path, sep: str, expected: str) -> None:
    payload = {
        "cwd": str(tmp_path),
        "conversationId": "conv-fallback-0",
        "invocationNum": 0,
        "prompt": f"Intro\n## Level Contract {sep} `{expected}`\nDo work",
    }
    with patch.object(
        guard.pcp_engine,
        "resolve_shift_card",
        return_value={"source": "interactive_default"},
    ), patch.object(time, "sleep") as mock_sleep:
        lvl = guard.resolve_caller_level(payload, tmp_path)

    assert lvl == expected
    mock_sleep.assert_called_once_with(0.04)


def test_req5_no_retry_delay_when_invocation_num_gt_0(guard, tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "conversationId": "conv-later-1",
        "invocationNum": 1,
    }
    with patch.object(
        guard.pcp_engine,
        "resolve_shift_card",
        return_value={"source": "interactive_default"},
    ), patch.object(time, "sleep") as mock_sleep:
        lvl = guard.resolve_caller_level(payload, tmp_path)

    assert lvl == "L0"
    mock_sleep.assert_not_called()


def test_l2_temp_state_path_scoped_by_workspace_when_no_conversation_id(guard, tmp_path: Path) -> None:
    cwd_a = tmp_path / "repo_a"
    cwd_b = tmp_path / "repo_b"
    cwd_a.mkdir()
    cwd_b.mkdir()

    payload_a = {"cwd": str(cwd_a)}
    payload_b = {"cwd": str(cwd_b)}
    payload_b_ws = {"workspacePaths": [str(cwd_b)]}
    payload_cid = {"cwd": str(cwd_a), "conversationId": "conv-explicit-123"}
    payload_none: dict[str, Any] = {}

    path_a = guard._l2_temp_state_path(payload_a)
    path_b = guard._l2_temp_state_path(payload_b)
    path_b_ws = guard._l2_temp_state_path(payload_b_ws)
    path_cid = guard._l2_temp_state_path(payload_cid)
    path_none = guard._l2_temp_state_path(payload_none)

    # (a) Distinct default_<hash> filenames for different cwds, stable for workspacePaths
    assert path_a != path_b
    assert path_a.name.startswith("fractalpus_topology_l2_default_")
    assert path_b.name.startswith("fractalpus_topology_l2_default_")
    assert path_b_ws == path_b
    assert path_none.name == "fractalpus_topology_l2_default.json"

    # (d) Explicit conversationId-keyed path remains unchanged
    assert path_cid.name == "fractalpus_topology_l2_conv-explicit-123.json"

    try:
        # Clean slate for temp files created by this test
        for p in (path_a, path_b):
            if p.exists():
                p.unlink()

        # (b) & (c) Editing 2 files in cwd_a persists within cwd_a and does NOT leak to cwd_b
        edit_a1 = {
            "cwd": str(cwd_a),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(cwd_a / "src" / "a1.py")}},
        }
        edit_a2 = {
            "cwd": str(cwd_a),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(cwd_a / "src" / "a2.py")}},
        }
        edit_b1 = {
            "cwd": str(cwd_b),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(cwd_b / "src" / "b1.py")}},
        }

        res_a1 = guard.handle_payload(edit_a1)
        assert res_a1.get("decision") != "deny", res_a1
        res_a2 = guard.handle_payload(edit_a2)
        assert res_a2.get("decision") != "deny", res_a2

        # Multi-turn state preserved within cwd_a
        state_a = guard._load_l2_state(payload_a)
        assert len(state_a["edited_files"]) == 2

        # Isolated in cwd_b: no leakage from cwd_a
        state_b_before = guard._load_l2_state(payload_b)
        assert state_b_before["edited_files"] == []
        assert state_b_before["subagent_spawns"] == 0

        res_b1 = guard.handle_payload(edit_b1)
        assert res_b1.get("decision") != "deny", res_b1
        state_b_after = guard._load_l2_state(payload_b)
        assert len(state_b_after["edited_files"]) == 1
        assert state_b_after["edited_files"] != state_a["edited_files"]
    finally:
        for p in (path_a, path_b):
            if p.exists():
                p.unlink()
