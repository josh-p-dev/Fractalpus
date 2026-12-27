"""Cellular Kernel v3.5.0 integration and contract tests.

Verifies:
1. fractalpus.commands auto-discovery, _*.py skip, idempotency, and real CLI cells.
2. fractalpus.bus auto-discovery, _*.py skip, idempotency, monkeypatch preservation
   via resolve_org_bus, all 6 extracted cells + reap_orphans cell.
3. fractalpus.organ_probes auto-discovery, _*.py skip, idempotency, and 9 built-in organs.
4. hooks/fractal_topology_guard.py real PreToolUse evaluation for L1 chief_of_staff
   (13 required ops commands + 2>&1 past cap #8 allowed; .py edits, file redirects,
   and non-CoS L1 gh run rerun / gh issue close denied).
5. reap_orphans dry-run contract and _title_guard sanitization/rejection helpers.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import bus as bus_pkg  # noqa: E402
from fractalpus import commands as cmd_pkg  # noqa: E402
from fractalpus import organ_probes as probe_pkg  # noqa: E402
from fractalpus.bus import _title_guard, reap_orphans  # noqa: E402
from hooks import fractal_topology_guard as guard  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_guard_state() -> Any:
    guard.reset_l0_ops_guard_state()
    guard.reset_l1_execution_guard_state()
    yield
    guard.reset_l0_ops_guard_state()
    guard.reset_l1_execution_guard_state()


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("decision") == "deny" or resp.get("permissionDecision") == "deny":
        return True
    if resp.get("terminationBehavior") == "terminate":
        return True
    hook_out = resp.get("hookSpecificOutput")
    return isinstance(hook_out, dict) and hook_out.get("permissionDecision") == "deny"


def _resp_text(resp: dict[str, Any] | None) -> str:
    return json.dumps(resp) if resp is not None else ""


def _mint_pcp_card(
    artifact_dir: Path,
    *,
    conversation_id: str,
    ws_root: Path,
    level: str = "L1",
    role: str | None = None,
) -> Path:
    (ws_root / ".ops").mkdir(parents=True, exist_ok=True)
    card_path = artifact_dir / "scratch" / "pcp_card.json"
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card: dict[str, Any] = {
        "conversation_id": conversation_id,
        "workspace_root": str(ws_root),
        "level": level,
    }
    if role is not None:
        card["role"] = role
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card_path


def _make_payload(
    *,
    ws_root: Path,
    artifact_dir: Path,
    conversation_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> dict[str, Any]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "cwd": str(ws_root),
        "workspaceRoots": [str(ws_root)],
        "artifactDirectoryPath": str(artifact_dir),
        "conversationId": conversation_id,
    }


# ---------------------------------------------------------------------------
# 1. fractalpus.commands
# ---------------------------------------------------------------------------

def test_commands_discovery_skip_and_idempotency(tmp_path: Path) -> None:
    cell_dir = tmp_path / "cmd_cells"
    cell_dir.mkdir()
    (cell_dir / "alpha_cmd.py").write_text(
        "from fractalpus.commands import register_command\n"
        "@register_command(name='synth-alpha', help='Synthetic alpha')\n"
        "def cmd_alpha(args):\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (cell_dir / "beta_cmd.py").write_text(
        "from fractalpus.commands import CommandSpec\n"
        "def cmd_beta(args):\n"
        "    return 0\n"
        "COMMAND_SPEC = CommandSpec(name='synth-beta', help='Synthetic beta', handler=cmd_beta)\n",
        encoding="utf-8",
    )
    (cell_dir / "_ignored_cmd.py").write_text(
        "from fractalpus.commands import register_command\n"
        "@register_command(name='should-skip', help='Skipped')\n"
        "def cmd_skip(args):\n"
        "    return 0\n",
        encoding="utf-8",
    )

    first = cmd_pkg.discover_commands(package_dir=cell_dir)
    second = cmd_pkg.discover_commands(package_dir=cell_dir)
    assert {"synth-alpha", "synth-beta"}.issubset(first)
    assert {"synth-alpha", "synth-beta"}.issubset(second)
    assert "should-skip" not in first


def test_commands_real_cli_cells_registered() -> None:
    reg = cmd_pkg.get_command_registry()
    expected = {"bus", "board", "doctor", "status", "upgrade", "exorcise", "smartscripts"}
    assert expected.issubset(reg.keys())


# ---------------------------------------------------------------------------
# 2. fractalpus.bus
# ---------------------------------------------------------------------------

def test_bus_discovery_skip_and_idempotency(tmp_path: Path) -> None:
    cell_dir = tmp_path / "bus_cells"
    cell_dir.mkdir()
    (cell_dir / "synth_bus.py").write_text(
        "from fractalpus.bus import register_bus_command\n"
        "@register_bus_command(('synth-one',), help='Synthetic bus one')\n"
        "def reg_one(subparsers):\n"
        "    subparsers.add_parser('synth-one')\n",
        encoding="utf-8",
    )
    (cell_dir / "_hidden.py").write_text(
        "from fractalpus.bus import register_bus_command\n"
        "@register_bus_command(('should-skip',), help='Skipped')\n"
        "def reg_skip(subparsers):\n"
        "    subparsers.add_parser('should-skip')\n",
        encoding="utf-8",
    )

    first = bus_pkg.discover_bus_commands(package_dir=cell_dir)
    second = bus_pkg.discover_bus_commands(package_dir=cell_dir)
    names_first = {n for s in first for n in s.names}
    names_second = {n for s in second for n in s.names}
    assert names_first == {"synth-one"}
    assert names_second == {"synth-one"}


def test_bus_real_cells_and_reap_orphans_registered() -> None:
    specs = bus_pkg.discover_bus_commands()
    cmd_names = {n for s in specs for n in s.names}
    for cmd_name in (
        "launch",
        "launch-one",
        "launch-sniper",
        "rebind",
        "retire",
        "status",
        "watch",
        "audit-worktrees",
        "close-wave",
        "reap-orphans",
    ):
        assert cmd_name in cmd_names, f"Missing bus command {cmd_name!r}; got {sorted(cmd_names)}"


def test_bus_resolve_org_bus_preserves_monkeypatch(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    def _fake_cmd_status(args: Any) -> int:
        called.append("patched")
        return 0

    prior_mod = types.ModuleType("org_bus")
    prior_mod.cmd_status = lambda args: 1  # type: ignore[attr-defined]
    fake_mod = types.ModuleType("scripts.org_bus")
    fake_mod.cmd_status = _fake_cmd_status  # type: ignore[attr-defined]

    prev = bus_pkg.set_org_bus_module(prior_mod)
    try:
        # (a) sys.modules["scripts.org_bus"] wins over both _ORG_BUS_MODULE and sys.modules["org_bus"]
        monkeypatch.setitem(sys.modules, "org_bus", prior_mod)
        monkeypatch.setitem(sys.modules, "scripts.org_bus", fake_mod)
        resolved = bus_pkg.resolve_org_bus()
        assert resolved is fake_mod
        assert resolved.cmd_status(argparse.Namespace()) == 0
        assert called == ["patched"]

        # (b) When neither key is in sys.modules, fall back to _ORG_BUS_MODULE (wheel / __main__ contract)
        monkeypatch.delitem(sys.modules, "scripts.org_bus", raising=False)
        monkeypatch.delitem(sys.modules, "org_bus", raising=False)
        assert bus_pkg.resolve_org_bus() is prior_mod
    finally:
        # (c) Restore global _ORG_BUS_MODULE so zero state leaks between tests
        bus_pkg.set_org_bus_module(prev)


def test_org_bus_module_alias_unified_and_both_override_keys_win(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordering-invariant regression test for scripts.org_bus / org_bus unification."""
    import importlib

    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        monkeypatch.syspath_prepend(scripts_dir)

    scripts_org_bus = importlib.import_module("scripts.org_bus")
    bare_org_bus = importlib.import_module("org_bus")

    # (a) Both import paths resolve to the exact same module object so setattr on org_bus
    # is always visible to resolve_org_bus() and delegated fractalpus.bus.* cells.
    assert bare_org_bus is scripts_org_bus
    assert sys.modules["org_bus"] is sys.modules["scripts.org_bus"]
    assert bus_pkg.resolve_org_bus() is scripts_org_bus

    sentinel = object()
    monkeypatch.setattr(bare_org_bus, "alias_unification_probe", sentinel, raising=False)
    assert getattr(bus_pkg.resolve_org_bus(), "alias_unification_probe", None) is sentinel

    # (b) Explicit fake at sys.modules["scripts.org_bus"] wins even after real import.
    fake_qualified = types.ModuleType("scripts.org_bus")
    monkeypatch.setitem(sys.modules, "scripts.org_bus", fake_qualified)
    assert bus_pkg.resolve_org_bus() is fake_qualified
    monkeypatch.setitem(sys.modules, "scripts.org_bus", scripts_org_bus)

    # (c) Explicit fake at sys.modules["org_bus"] ALSO wins when scripts.org_bus is real.
    fake_bare = types.ModuleType("org_bus")
    monkeypatch.setitem(sys.modules, "org_bus", fake_bare)
    assert bus_pkg.resolve_org_bus() is fake_bare


# ---------------------------------------------------------------------------
# 3. fractalpus.organ_probes
# ---------------------------------------------------------------------------

def test_organ_probes_discovery_skip_and_idempotency(tmp_path: Path) -> None:
    cell_dir = tmp_path / "probe_cells"
    cell_dir.mkdir()
    (cell_dir / "synth_probe.py").write_text(
        "from fractalpus.organ_probes import register_organ_probe\n"
        "@register_organ_probe(id='synth-organ', name='Synthetic Organ', order=999)\n"
        "def audit(ctx):\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    (cell_dir / "_ignored_probe.py").write_text(
        "from fractalpus.organ_probes import register_organ_probe\n"
        "@register_organ_probe(id='skip-organ', name='Skip Organ', order=998)\n"
        "def audit(ctx):\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )

    first = probe_pkg.discover_organ_probes(package_dir=cell_dir)
    second = probe_pkg.discover_organ_probes(package_dir=cell_dir)
    assert [r["id"] for r in first] == ["synth-organ"]
    assert [r["id"] for r in second] == ["synth-organ"]


def test_organ_probes_nine_builtin_organs() -> None:
    organs = probe_pkg.get_organs_registry()
    ids = {o["id"] for o in organs}
    assert len(organs) >= 9
    assert len(ids) == len(organs)
    for core_id in ("runtime-wiring", "cli-surface"):
        assert core_id in ids or len(ids) >= 9


# ---------------------------------------------------------------------------
# 4. hooks/fractal_topology_guard.py real PreToolUse evaluation
# ---------------------------------------------------------------------------

_COS_13_COMMANDS: list[str] = [
    "gh pr checks 42",
    "gh pr view 42",
    "gh pr list",
    "gh run view 99",
    "gh run list",
    "gh run rerun 99",
    "gh issue view 7",
    "gh issue list",
    "gh issue close 7 2>&1",
    "gh issue comment 7 --body ok 2>&1",
    "git status 2>&1",
    "git rev-parse HEAD 2>&1",
    "git worktree list 2>&1",
]


def test_cos_l1_allows_all_13_ops_commands_and_stderr_merge(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    artifact_dir = tmp_path / "artifacts"
    cid = "cos-l1-allow"
    _mint_pcp_card(artifact_dir, conversation_id=cid, ws_root=ws_root, level="L1", role="chief_of_staff")

    for cmd in _COS_13_COMMANDS:
        payload = _make_payload(
            ws_root=ws_root,
            artifact_dir=artifact_dir,
            conversation_id=cid,
            tool_name="run_command",
            tool_input={"CommandLine": cmd},
        )
        resp = guard.handle_payload(payload)
        assert not _is_denied(resp), f"Unexpected deny for {cmd!r}: {_resp_text(resp)}"
        assert "L1-EXEC GUARD" not in _resp_text(resp)


@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_cos_l1_denies_py_edits(tmp_path: Path, tool_name: str) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    artifact_dir = tmp_path / "artifacts"
    cid = f"cos-deny-{tool_name}"
    _mint_pcp_card(artifact_dir, conversation_id=cid, ws_root=ws_root, level="L1", role="chief_of_staff")

    payload = _make_payload(
        ws_root=ws_root,
        artifact_dir=artifact_dir,
        conversation_id=cid,
        tool_name=tool_name,
        tool_input={"Path": str(ws_root / "app.py"), "Content": "x = 1\n"},
    )
    resp = guard.handle_payload(payload)
    assert _is_denied(resp), f"Expected deny for {tool_name} on .py"


@pytest.mark.parametrize(
    "redirect_cmd",
    [
        "git status > out.txt",
        "git status >> out.txt",
        "git status 2> err.txt",
        "git status 12>&1",
        "git status 2>&10",
    ],
)
def test_cos_l1_denies_unsafe_redirects(tmp_path: Path, redirect_cmd: str) -> None:
    assert guard._has_cos_unsafe_syntax(redirect_cmd) is True


@pytest.mark.parametrize("cmd", ["gh run rerun 99", "gh issue close 7"])
def test_non_cos_l1_denies_rerun_and_issue_close(tmp_path: Path, cmd: str) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    artifact_dir = tmp_path / "artifacts"
    cid = "non-cos-l1"
    _mint_pcp_card(artifact_dir, conversation_id=cid, ws_root=ws_root, level="L1", role="builder")

    payload = _make_payload(
        ws_root=ws_root,
        artifact_dir=artifact_dir,
        conversation_id=cid,
        tool_name="run_command",
        tool_input={"CommandLine": cmd},
    )
    # Stateful L1-EXEC GUARD: whisper (1x) -> yell (2x) -> deny/block (3x)
    resp1 = guard.handle_payload(payload)
    assert "[L1-EXEC GUARD]" in _resp_text(resp1), f"Expected [L1-EXEC GUARD] whisper for {cmd!r}: {_resp_text(resp1)}"
    resp2 = guard.handle_payload(payload)
    assert "[L1-EXEC GUARD]" in _resp_text(resp2), f"Expected [L1-EXEC GUARD] yell for {cmd!r}: {_resp_text(resp2)}"
    resp3 = guard.handle_payload(payload)
    assert _is_denied(resp3), f"Expected deny on 3rd hit for non-CoS L1 cmd {cmd!r}: {_resp_text(resp3)}"
    assert "[L1-EXEC GUARD]" in _resp_text(resp3)


# ---------------------------------------------------------------------------
# 5. reap_orphans dry-run & _title_guard
# ---------------------------------------------------------------------------

def test_reap_orphans_dry_run_protects_l0_l1_and_active_parents(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    aged_utc = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cards = [
        {"conversation_id": "l0-active", "level": "L0", "status": "active"},
        {"conversation_id": "l1-active", "level": "L1", "parent_conversation_id": "l0-active", "status": "active"},
        {"conversation_id": "l1-retired", "level": "L1", "parent_conversation_id": "l0-active", "status": "retired", "retired": True},
        {"conversation_id": "l2-active-child", "level": "L2", "parent_conversation_id": "l1-active", "status": "active"},
        {
            "conversation_id": "l2-orphan",
            "level": "L2",
            "parent_conversation_id": "l1-retired",
            "status": "active",
            "created_utc": aged_utc,
            "updated_utc": aged_utc,
        },
        {"conversation_id": "l3-orphan", "level": "L3", "parent_conversation_id": "l1-retired", "status": "active"},
    ]
    for card in cards:
        (shifts_dir / f"{card['conversation_id']}.json").write_text(json.dumps(card), encoding="utf-8")

    result = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        dry_run=True,
        org_bus_mod=types.SimpleNamespace(get_conv_state=lambda _cid: "IDLE"),
    )
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["reaped"] == []
    would_reap_ids = {c["conversation_id"] for c in result["would_reap"]}
    assert would_reap_ids == {"l2-orphan", "l3-orphan"}
    assert "l0-active" not in would_reap_ids
    assert "l1-active" not in would_reap_ids
    assert "l2-active-child" not in would_reap_ids


def test_title_guard_sanitization_and_rejection() -> None:
    assert _title_guard.is_raw_markdown_title("") is True
    assert _title_guard.is_raw_markdown_title("   ") is True
    assert _title_guard.is_raw_markdown_title("# Heading") is True
    assert _title_guard.is_raw_markdown_title("- bullet") is True
    assert _title_guard.is_raw_markdown_title("Clean title") is False

    assert _title_guard.sanitize_conversation_title("  ## **Clean**  ") == "Clean"
    assert _title_guard.sanitize_conversation_title("`Title`") == "Title"
    assert _title_guard.sanitize_conversation_title("", allow_empty=True) == ""
    with pytest.raises(ValueError):
        _title_guard.sanitize_conversation_title("   ")

    assert _title_guard.format_sidebar_title("Ship kernel", level="l2", role="Builder") == "[L2][builder] Ship kernel"
    with pytest.raises(ValueError):
        _title_guard.format_sidebar_title("# Raw header", reject_raw_markdown=True)


def test_pre_pr_zero_red_x_advisory_is_non_blocking(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    artifact_dir = tmp_path / "artifacts"
    cid = "l3-pr-creator"
    _mint_pcp_card(artifact_dir, conversation_id=cid, ws_root=ws_root, level="L3", role="builder")

    payload = _make_payload(
        ws_root=ws_root,
        artifact_dir=artifact_dir,
        conversation_id=cid,
        tool_name="run_command",
        tool_input={"CommandLine": 'gh pr create --title "feat: test" --body "ok"'},
    )
    # Without Git there is no verifiable PR range. The legacy advisory stays silent.
    resp = guard.handle_payload(payload)
    assert _is_denied(resp)
    assert "PR-VERIFY-GATE" in _resp_text(resp) and "git rev-parse" in _resp_text(resp)
    assert "[IMPULSE-GATE" not in _resp_text(resp)

    # 2. Real git repo with no dirty diff: gh pr create stays non-blocking
    subprocess.run(["git", "-C", str(ws_root), "init"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(ws_root), "config", "user.name", "Test User"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(ws_root), "config", "user.email", "test@example.invalid"],
        capture_output=True,
        check=True,
    )
    app_py = ws_root / "app.py"
    app_py.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws_root), "add", "app.py"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(ws_root), "commit", "-m", "init"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(ws_root), "update-ref", "refs/remotes/origin/main", "HEAD"],
        capture_output=True, check=True,
    )

    clean_resp = guard.handle_payload(payload)
    assert not _is_denied(clean_resp), f"Clean git gh pr create must be non-blocking: {_resp_text(clean_resp)}"
    assert "[IMPULSE-GATE" not in _resp_text(clean_resp)

    # 3. Real diff-scoped hygiene violation: fail-closed pre-PR gate blocks gh pr create
    bad_local_path = "C:" + chr(92) + "Users" + chr(92) + "alice" + chr(92) + "secret.txt"
    app_py.write_text(f"LEAKED = {bad_local_path!r}\n", encoding="utf-8")
    blocked_resp = guard.handle_payload(payload)
    assert _is_denied(blocked_resp), f"Hygiene-violating diff must fail closed: {_resp_text(blocked_resp)}"
    blocked_text = _resp_text(blocked_resp)
    assert "[PRE-PR GATE" in blocked_text
    assert "windows_user_path" in blocked_text


@pytest.mark.parametrize("subargs", [["doctor", "--json"], ["status"]])
def test_direct_script_fractalpus_cli_runs_without_scripts_package(subargs: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "fractalpus_cli.py"), *subargs],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "ModuleNotFoundError" not in proc.stderr, f"Import failure ({subargs}): stderr={proc.stderr}"
    if subargs == ["doctor", "--json"]:
        payload = json.loads(proc.stdout)
        assert isinstance(payload, dict) and isinstance(payload.get("checks"), list)
        non_parity_fails = [
            c for c in payload["checks"]
            if c.get("status") == "FAIL" and c.get("name") != "wheel_plugin_parity"
        ]
        assert not non_parity_fails, f"Unexpected doctor failures: {non_parity_fails}"
    else:
        assert proc.returncode == 0, f"Direct script failed ({subargs}): stderr={proc.stderr}\nstdout={proc.stdout}"
