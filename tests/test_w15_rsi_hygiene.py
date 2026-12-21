"""Tests for Wave 15 RSI hygiene fixes (#371, Epic #326).

Covers:
1. Sniper L2 (`sniper: true` and `role == "sniper"` / `composable_role == "sniper"`)
   exemptions from L2 child-launch / 8-shell-command escalation hard-blocks, plus
   explicit `sniper: false` override and non-sniper enforcement.
2. `fractalpus_cli.py bus ...` recognition (including quoted paths, back/forward
   slashes, python/python3/py) for both L0/L1 bus control exemptions (`retire`,
   `status`, `watch`, `validate`, `rotate-shift`, `rebind`, `prune-cards`,
   `audit-worktrees`) and illegal tier-skip / L4+ launch detection, while keeping
   chained non-bus commands non-exempt.
3. `org_bus.cmd_launch` structured flushed JSON summary on stdout for multi-slot
   success, idempotent re-run skip, and partial failure (preserving exact slot IDs
   and conversation_ids even when raising on failure), plus sniper shift-card
   propagation.
4. `gh_board` rejecting `--status done` with an explicit `fractalpus board close
   --issue <N>` hint while keeping `done` out of `VALID_STATUSES`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


_HELPER_PATH = REPO_ROOT / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)


def _load_module(name: str, path: Path):
    return _HELPER_MOD.load_sibling_module(path.stem, base_dir=path.parent, cache_name=name)


guard = _load_module("fractal_topology_guard_w15", HOOKS_DIR / "fractal_topology_guard.py")
org_bus = _load_module("org_bus_w15", SCRIPTS_DIR / "org_bus.py")
gh_board = _load_module("gh_board_w15", SCRIPTS_DIR / "gh_board.py")


def _write_repo_cfg(repo: Path, *, l2_enforce_mode: str = "strict", soft_limit: int = 0) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg = {
        "topology": {
            "enforce_topology_hook": True,
            "l2_enforce_mode": l2_enforce_mode,
            "l2_direct_edit_soft_limit": soft_limit,
        }
    }
    (ops / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")


def _write_shift_card(art_dir: Path, card: dict[str, Any]) -> None:
    scratch = art_dir / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / "pcp_card.json").write_text(json.dumps(card), encoding="utf-8")


def _cmd_payload(
    repo: Path,
    art_dir: Path,
    level: str,
    cmd: str,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "conversationId": extra.pop("conversationId", "cid-w15-test"),
        "cwd": str(repo),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd},
        },
    }
    payload.update(extra)
    return payload


def _make_batch_args(tmp_path: Path, manifest_path: Path, **overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "manifest": str(manifest_path),
        "project_id": "proj-w15",
        "repo_root": str(tmp_path),
        "shifts_dir": str(tmp_path / "shifts"),
        "parent_cid": "parent-l2-w15",
        "slot": "",
        "allow_glob_overlap": False,
        "force_relaunch": False,
        "strict_topology": False,
        "no_gh_issue": True,
        "allow_peer_takeover": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# Fix 1: Sniper L2 exemption (sniper: true, role == "sniper", overrides)
# ---------------------------------------------------------------------------


def test_l2_non_sniper_hard_blocked_at_8_shell_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / "art_non_sniper"
    _write_repo_cfg(repo)
    _write_shift_card(art, {"level": "L2", "role": "builder"})

    for i in range(7):
        res = guard.handle_payload(_cmd_payload(repo, art, "L2", f"pytest -q tests/test_{i}.py"))
        assert res.get("decision") == "allow", f"unexpected block at step {i + 1}: {res}"

    blocked = guard.handle_payload(_cmd_payload(repo, art, "L2", "pytest -q tests/test_7.py"))
    assert blocked.get("decision") == "deny"
    assert "non-exempt shell commands with zero child launches" in blocked["reason"]


@pytest.mark.parametrize(
    "card_data",
    [
        {"level": "L2", "role": "builder", "sniper": True},
        {"level": "L2", "role": "sniper"},
        {"level": "L2", "role": "SNIPER"},
        {"level": "L2", "role": "builder", "composable_role": "sniper"},
    ],
)
def test_l2_sniper_card_exempt_from_8_shell_command_hard_block(
    tmp_path: Path, card_data: dict[str, Any]
) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / "art_sniper"
    _write_repo_cfg(repo)
    _write_shift_card(art, card_data)

    for i in range(10):
        res = guard.handle_payload(_cmd_payload(repo, art, "L2", f"pytest -q tests/test_{i}.py"))
        assert res.get("decision") == "allow", f"sniper blocked at step {i + 1}: {res}"


def test_l2_sniper_payload_role_exempt_and_explicit_false_override_blocked(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_repo_cfg(repo)

    # Payload role="sniper" (case-insensitive) exempts without card
    art_ok = tmp_path / "art_payload_role"
    for i in range(9):
        res = guard.handle_payload(
            _cmd_payload(repo, art_ok, "L2", f'python -c "pass" # {i}', role="Sniper")
        )
        assert res.get("decision") == "allow"

    # Explicit sniper=False overrides role="sniper" in card
    art_override = tmp_path / "art_override"
    _write_shift_card(art_override, {"level": "L2", "role": "sniper", "sniper": True})
    for i in range(7):
        res = guard.handle_payload(
            _cmd_payload(repo, art_override, "L2", f'python -c "pass" # {i}', sniper=False)
        )
        assert res.get("decision") == "allow"
    blocked = guard.handle_payload(
        _cmd_payload(repo, art_override, "L2", 'python -c "pass" # 7', sniper=False)
    )
    assert blocked.get("decision") == "deny"
    assert "non-exempt shell commands" in blocked["reason"]


# ---------------------------------------------------------------------------
# Fix 2: fractalpus_cli.py bus recognition & control exemptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        r"fractalpus bus retire --archive --slot s1",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus retire --archive --slot s1",
        r'python "D:\Fractalpus\scripts\fractalpus_cli.py" bus retire --archive --slot s1',
        r"python3 /repo/scripts/fractalpus_cli.py bus status --summary",
        r"py scripts\fractalpus_cli.py bus watch --manifest m.json",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus rebind --slot s1 --cid c1",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus prune-cards",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus audit-worktrees",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus validate --kind done --file DONE.json",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus rotate-shift --shift-id s1",
    ],
)
def test_bus_control_cmds_exempt_at_l0_and_l1(tmp_path: Path, cmd: str) -> None:
    assert guard._is_exempt_bus_control_cmd(cmd) is True

    repo = tmp_path / "repo"
    art_l1 = tmp_path / "art_l1"
    _write_repo_cfg(repo)
    for _ in range(10):
        res = guard.handle_payload(_cmd_payload(repo, art_l1, "L1", cmd))
        assert res.get("decision") == "allow", f"L1 blocked exempt cmd {cmd!r}: {res}"

    # At L0, bare `bus retire` is redirected to chief_of_staff by the L0
    # ops-surface guard (test_l0_ops_guard.py); `bus retire --archive` and
    # other bus control commands remain directly allowed at L0 (#1299).
    art_l0 = tmp_path / "art_l0"
    res_l0 = guard.handle_payload(_cmd_payload(repo, art_l0, "L0", cmd))
    if "bus retire" in cmd and "--archive" not in cmd:
        assert res_l0.get("decision") is None
        assert "L0-OPS GUARD" in res_l0["injectSteps"][0]["systemMessage"]["systemMessage"]
    else:
        assert res_l0.get("decision") == "allow", f"L0 blocked exempt cmd {cmd!r}: {res_l0}"


@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus bus status; rm -rf tmp",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus status; echo hi",
        r"python D:\Fractalpus\scripts\fractalpus_cli.py bus retire --slot s1 | pytest -q",
    ],
)
def test_chained_non_bus_cmd_not_exempt(cmd: str) -> None:
    assert guard._is_exempt_bus_control_cmd(cmd) is False


@pytest.mark.parametrize(
    "caller,cmd,expected_fragment",
    [
        ("L0", r"python D:\Fractalpus\scripts\fractalpus_cli.py bus launch-one --level L3 --role builder", "cannot launch"),
        ("L0", r'python "D:/Fractalpus/scripts/fractalpus_cli.py" bus launch-one --level L2 --role builder', "cannot launch"),
        ("L1", r"python3 /repo/scripts/fractalpus_cli.py bus launch-one --level L3 --role builder", "cannot launch"),
        ("L2", r"py scripts\fractalpus_cli.py bus launch-one --level L4 --role builder", "L4"),
    ],
)
def test_fractalpus_cli_bus_illegal_tier_launch_caught(
    tmp_path: Path, caller: str, cmd: str, expected_fragment: str
) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / f"art_{caller}"
    _write_repo_cfg(repo)
    res = guard.handle_payload(_cmd_payload(repo, art, caller, cmd))
    assert res.get("decision") == "deny", f"expected deny for {caller} cmd={cmd!r}, got {res}"
    assert expected_fragment.lower() in res["reason"].lower()


# ---------------------------------------------------------------------------
# Fix 3: org_bus.cmd_launch JSON stdout summary, idempotency, partial failure
# ---------------------------------------------------------------------------


def _write_two_slot_manifest(tmp_path: Path, *, sniper_first: bool = False) -> Path:
    brief_a = tmp_path / "brief_a.md"
    brief_b = tmp_path / "brief_b.md"
    brief_a.write_text("Brief A", encoding="utf-8")
    brief_b.write_text("Brief B", encoding="utf-8")
    conv_a: dict[str, Any] = {
        "slot": "slot-a",
        "title": "Slot A",
        "level": "L2",
        "role": "builder",
        "brief_path": str(brief_a),
        "output_dir": str(tmp_path / "out_a"),
        "owned_globs": ["src/a.py"],
        "no_gh_issue": True,
    }
    if sniper_first:
        conv_a["sniper"] = True
        conv_a["sniper_files"] = ["src/a.py"]
    conv_b: dict[str, Any] = {
        "slot": "slot-b",
        "title": "Slot B",
        "level": "L2",
        "role": "builder",
        "brief_path": str(brief_b),
        "output_dir": str(tmp_path / "out_b"),
        "owned_globs": ["src/b.py"],
        "no_gh_issue": True,
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"project_id": "proj-w15", "conversations": [conv_a, conv_b]}),
        encoding="utf-8",
    )
    return manifest_path


def _parse_last_json_line(stdout_text: str) -> dict[str, Any]:
    lines = [ln.strip() for ln in stdout_text.splitlines() if ln.strip()]
    assert lines, "expected non-empty stdout"
    return json.loads(lines[-1])


def test_cmd_launch_multi_slot_emits_json_summary_and_idempotent_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path = _write_two_slot_manifest(tmp_path, sniper_first=True)
    calls: list[str] = []

    def fake_create(**kwargs: Any):
        calls.append(kwargs["title"])
        cid = "cid-slot-a" if "Slot A" in kwargs["title"] else "cid-slot-b"
        return {"id": cid, "state": {"runState": "RUNNING"}}, "gemini-helium-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", fake_create)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **k: "gemini-helium-low")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **k: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **k: None)

    rc = org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))
    assert rc == 0
    assert len(calls) == 2

    out1 = capsys.readouterr().out
    summary1 = _parse_last_json_line(out1)
    assert summary1["ok"] is True
    assert summary1["launched_count"] == 2
    assert summary1["skipped_count"] == 0
    assert summary1["failed_count"] == 0
    assert {r["slot"]: r["conversation_id"] for r in summary1["launched"]} == {
        "slot-a": "cid-slot-a",
        "slot-b": "cid-slot-b",
    }

    # Verify sniper metadata was stamped onto minted shift card for slot-a
    card_a = json.loads((tmp_path / "out_a" / "pcp_card.json").read_text(encoding="utf-8"))
    assert card_a.get("sniper") is True
    assert card_a.get("sniper_files") == ["src/a.py"]

    # Idempotent re-run: neither slot is re-spawned, both appear in skipped JSON
    rc2 = org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))
    assert rc2 == 0
    assert len(calls) == 2

    out2 = capsys.readouterr().out
    summary2 = _parse_last_json_line(out2)
    assert summary2["ok"] is True
    assert summary2["launched_count"] == 0
    assert summary2["skipped_count"] == 2
    assert summary2["failed_count"] == 0
    assert {r["slot"]: r["conversation_id"] for r in summary2["skipped"]} == {
        "slot-a": "cid-slot-a",
        "slot-b": "cid-slot-b",
    }


def test_cmd_launch_partial_failure_emits_json_with_all_slots_before_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path = _write_two_slot_manifest(tmp_path)

    def fake_create(**kwargs: Any):
        if "Slot A" in kwargs["title"]:
            return {"id": "cid-slot-a-ok", "state": {"runState": "RUNNING"}}, "gemini-helium-low"
        raise RuntimeError("rpc boom for slot-b")

    monkeypatch.setattr(org_bus, "create_full_conversation", fake_create)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **k: "gemini-helium-low")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **k: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **k: None)

    with pytest.raises(RuntimeError, match="rpc boom for slot-b"):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))

    out = capsys.readouterr().out
    summary = _parse_last_json_line(out)
    assert summary["ok"] is False
    assert summary["launched_count"] == 1
    assert summary["failed_count"] == 1
    assert summary["launched"][0]["slot"] == "slot-a"
    assert summary["launched"][0]["conversation_id"] == "cid-slot-a-ok"
    assert summary["failed"][0]["slot"] == "slot-b"
    assert "rpc boom for slot-b" in summary["failed"][0]["error"]

    # Manifest persisted slot-a's conversation_id atomically before raising
    manifest_after = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_slot = {c["slot"]: c for c in manifest_after["conversations"]}
    assert by_slot["slot-a"]["conversation_id"] == "cid-slot-a-ok"
    assert not by_slot["slot-b"].get("conversation_id")


# ---------------------------------------------------------------------------
# Fix 4: gh_board --status done hint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_arg", ["done", "DONE", "status:done"])
def test_gh_board_done_status_rejected_with_close_hint(status_arg: str) -> None:
    assert "done" not in gh_board.VALID_STATUSES
    with pytest.raises(ValueError, match=r"Invalid status.*fractalpus board close --issue <N>"):
        gh_board.compute_status_label_delta(["status:in-progress"], status_arg)

    with pytest.raises(ValueError, match=r"Invalid status.*fractalpus board close --issue 304"):
        gh_board.compute_status_label_delta(["status:in-progress"], status_arg, issue_number=304)


def test_gh_board_cmd_transition_done_includes_issue_number_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gh_board, "resolve_repo", lambda explicit="": "owner/repo")
    monkeypatch.setattr(
        gh_board,
        "_get_issue_node",
        lambda repo, num: {"id": "N1", "number": num, "labels": [{"name": "status:in-progress"}]},
    )
    args = SimpleNamespace(repo="owner/repo", issue=371, status="done", comment="")
    with pytest.raises(ValueError, match=r"fractalpus board close --issue 371"):
        gh_board.cmd_transition(args)


# ---------------------------------------------------------------------------
# Fix 5: Physics-bounded max_parallel_* (0 / None = unbounded) & reminder prose
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_val", [0, None])
def test_load_topology_treats_zero_and_none_caps_as_unbounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_val: Any
) -> None:
    repo = tmp_path / f"repo_cap_{raw_val}"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg = {
        "topology": {
            "enforce_topology_hook": True,
            "max_parallel_l1": raw_val,
            "max_parallel_l2_per_l1": raw_val,
            "max_workers_per_l2": raw_val,
            "max_parallel_l3_per_l2": raw_val,
            "max_subagents_per_l3": raw_val,
        }
    }
    (ops / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(guard.config_loader, "resolve_topology", lambda cwd=None: dict(cfg["topology"]))

    topo = guard._load_topology(repo)
    for k in (
        "max_parallel_l1",
        "max_parallel_l2_per_l1",
        "max_workers_per_l2",
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
    ):
        assert topo[k] is None, f"expected {k}=None for raw_val={raw_val!r}, got {topo[k]!r}"

    msgs = [
        guard.build_guard_message("L0", "reminder", "L0", topo),
        guard._build_l2_strict_swarm_add_block_message(topo),
        guard._build_l2_soft_limit_zero_block_message("scripts/a.py", topo),
        guard._build_l2_pre_invocation_reminder(topo),
        guard._build_l2_pending_nudge({"edited_files": ["a.py"], "concern_buckets": ["code"]}, topo),
    ]
    for msg in msgs:
        assert "max 0" not in msg
        assert "max None" not in msg
        assert "physics-bounded" in msg.lower()
        assert "disjointness" in msg.lower()
        assert "backpressure" in msg.lower()


def test_positive_integer_caps_remain_backward_compatible() -> None:
    topo = {
        "fanout_law": {"L0": "org_bus:L1"},
        "max_parallel_l1": 3,
        "max_parallel_l2_per_l1": 4,
        "max_workers_per_l2": 5,
        "max_parallel_l3_per_l2": 2,
        "max_subagents_per_l3": 6,
        "l2_direct_edit_soft_limit": 2,
    }
    guard_msg = guard.build_guard_message("L0", "reminder", "L0", topo)
    assert "max_parallel_l1=3" in guard_msg
    assert "max_parallel_l2_per_l1=4" in guard_msg
    assert "max_workers_per_l2=5" in guard_msg
    assert "physics-bounded" in guard_msg.lower()
    assert "(max 2 per L2)" in guard._build_l2_strict_swarm_add_block_message(topo)
    assert "(max 2 per L2)" in guard._build_l2_soft_limit_zero_block_message("a.py", topo)
    l2_rem = guard._build_l2_pre_invocation_reminder(topo)
    assert "(max 6 per L3)" in l2_rem
    assert "(max 2 per L2)" in l2_rem
    assert "(max 2)" in guard._build_l2_pending_nudge({"edited_files": ["a.py"], "concern_buckets": ["code"]}, topo)


# ---------------------------------------------------------------------------
# Fix 6: Self-deadlock prevention & child_launches tracking (chief_s10 P0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "level,launch_cmd",
    [
        ("L1", "fractalpus bus launch-one --level L2 --role builder --slot s2"),
        ("L1", r"python D:\Fractalpus\scripts\fractalpus_cli.py bus launch-one --level L2 --role builder --slot s2"),
        ("L1", "Set-Location D:\\repo; fractalpus bus launch-one --level L2 --role builder --slot s2"),
        ("L1", "fractalpus bus launch --manifest m.json"),
        ("L1", "fractalpus bus launch-sniper --slot sn1"),
        ("L1", "fractalpus bus launch-one `\n  --level L2 `\n  --role builder --slot s_ml"),
        ("L2", "fractalpus bus launch-one --level L3 --role builder --slot s3"),
        ("L2", "fractalpus bus launch --manifest l3_manifest.json"),
        ("L2", "fractalpus bus launch-one `\r\n  --level=L3 `\r\n  --role builder --slot s3_ml"),
    ],
)
def test_legal_child_launch_never_deadlocks_after_10_shell_calls_and_tracks_counter(
    tmp_path: Path, level: str, launch_cmd: str
) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / f"art_{level}"
    _write_repo_cfg(repo)

    # First 7 non-exempt calls allowed, 8-10 blocked (pre-launch).
    for i in range(7):
        res = guard.handle_payload(_cmd_payload(repo, art, level, f'python -c "print({i})"'))
        assert res.get("decision") == "allow"
    for i in range(7, 10):
        res = guard.handle_payload(_cmd_payload(repo, art, level, f'python -c "print({i})"'))
        assert res.get("decision") == "deny"
        assert "zero child launches" in res["reason"]

    # Legal child launch MUST NOT deadlock and MUST increment child_launches.
    launch_res = guard.handle_payload(_cmd_payload(repo, art, level, launch_cmd))
    assert launch_res.get("decision") != "deny", f"self-deadlock on {level} {launch_cmd!r}: {launch_res}"

    state_file = art / "scratch" / ".topology_l2_state.json"
    st = json.loads(state_file.read_text(encoding="utf-8"))
    assert int(st.get("child_launches") or 0) >= 1, f"child_launches not incremented for {launch_cmd!r}: {st}"

    # Subsequent non-exempt shell calls are no longer blocked as "zero child launches".
    post_res = guard.handle_payload(_cmd_payload(repo, art, level, 'python -c "print(0)"'))
    assert post_res.get("decision") == "allow", f"post-launch call still blocked: {post_res}"


@pytest.mark.parametrize(
    "level,illegal_cmd",
    [
        ("L1", "fractalpus bus launch-one --level L3 --role builder --slot bad"),
        ("L1", "fractalpus bus launch-one `\n  --level L3 `\n  --role builder --slot bad_ml"),
        ("L0", "fractalpus bus launch-one --level L2 --role builder --slot bad"),
        ("L2", "fractalpus bus launch-one --level L4 --role builder --slot bad"),
    ],
)
def test_illegal_tier_launch_still_blocked_after_10_shell_calls(
    tmp_path: Path, level: str, illegal_cmd: str
) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / f"art_bad_{level}"
    _write_repo_cfg(repo)
    for i in range(10):
        guard.handle_payload(_cmd_payload(repo, art, level, f'python -c "print({i})"'))
    res = guard.handle_payload(_cmd_payload(repo, art, level, illegal_cmd))
    assert res.get("decision") == "deny"


# ---------------------------------------------------------------------------
# Astra Audit P1 Regression Tests (4 findings)
# ---------------------------------------------------------------------------


def test_p1_spoofed_manifest_and_help_do_not_count_as_child_launch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / "art_spoof"
    _write_repo_cfg(repo)

    # Spoofed --manifest in a separate chained segment + --help
    assert guard._is_legal_child_launch("L1", "fractalpus bus launch --help; echo --manifest fake") is False
    # Missing operand for --manifest
    assert guard._is_legal_child_launch("L1", "fractalpus bus launch --manifest") is False
    # Valid manifest in same launch segment still counts
    assert guard._is_legal_child_launch("L1", "fractalpus bus launch --manifest m.json") is True
    assert guard._is_legal_child_launch("L1", 'fractalpus bus launch --manifest="D:/ops/m.json"') is True

    # End-to-end: after 7 calls, spoofed command is NOT treated as a child launch
    for i in range(7):
        assert guard.handle_payload(_cmd_payload(repo, art, "L1", f'python -c "print({i})"')).get("decision") == "allow"
    spoof = guard.handle_payload(
        _cmd_payload(repo, art, "L1", "fractalpus bus launch --help; echo --manifest fake")
    )
    assert spoof.get("decision") == "deny"
    assert "zero child launches" in spoof["reason"]


@pytest.mark.parametrize(
    "cmd",
    [
        "python -m pytest # fractalpus_cli.py bus status",
        "pytest -q # fractalpus bus retire --slot s1",
        "echo hi # fractalpus bus status",
    ],
)
def test_p1_inline_comments_do_not_exempt_non_bus_commands(cmd: str) -> None:
    assert guard._is_exempt_bus_control_cmd(cmd) is False
    assert guard._match_l1_execution_surface(cmd) != "" or cmd.startswith("echo ")


def test_p1_inline_comment_after_real_bus_cmd_and_quoted_hash_preserved() -> None:
    assert guard._is_exempt_bus_control_cmd("fractalpus bus status # check health") is True
    assert guard._is_legal_child_launch("L1", 'fractalpus bus launch-one --level L2 --title "fix #371"') is True


def test_p1_posix_continuation_does_not_bypass_forbidden_depth_detection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    art = tmp_path / "art_posix"
    _write_repo_cfg(repo)

    posix_cmd = "python fractalpus_cli.py bus launch-one --lev\\\nel L4"
    res = guard.handle_payload(_cmd_payload(repo, art, "L1", posix_cmd))
    assert res.get("decision") == "deny"
    assert "l4" in res["reason"].lower()

    ps_split_cmd = "python fractalpus_cli.py bus launch-one --lev`\nel L4"
    res_ps = guard.handle_payload(_cmd_payload(repo, art, "L1", ps_split_cmd))
    assert res_ps.get("decision") == "deny"
    assert "l4" in res_ps["reason"].lower()


def test_p1_post_create_banned_model_preserves_cid_and_blocks_duplicate_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path = _write_two_slot_manifest(tmp_path)
    create_calls: list[str] = []

    def fake_call_cs(method: str, payload: dict[str, Any]):
        if method == "CreateConversation":
            title = str(payload.get("title") or "")
            create_calls.append(title)
            if "Slot A" in title:
                return {"conversation": {"id": "cid-a-ok", "model": "gemini-helium-low", "state": {"runState": "RUNNING"}}}
            return {"conversation": {"id": "cid-b-banned", "model": "claude-opus-4", "state": {"runState": "RUNNING"}}}
        return {}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **k: "gemini-helium-low")
    monkeypatch.setattr(org_bus, "validate_child_model", lambda *a, **k: None)
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **k: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **k: None)
    monkeypatch.setattr(
        org_bus.config_loader,
        "is_model_banned",
        lambda m, allow_l0=False, cwd=None, **kwargs: ("claude" in str(m).lower(), "banned"),
    )

    with pytest.raises(org_bus.PostCreateVerificationError, match="cid-b-banned"):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))

    out = capsys.readouterr().out
    summary = _parse_last_json_line(out)
    assert summary["ok"] is False
    assert summary["launched_count"] == 1
    assert summary["failed_count"] == 1
    assert summary["failed"][0]["slot"] == "slot-b"
    assert summary["failed"][0]["conversation_id"] == "cid-b-banned"

    # Durable quarantine record persisted in manifest
    manifest_after = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_slot = {c["slot"]: c for c in manifest_after["conversations"]}
    assert by_slot["slot-b"]["conversation_id"] == "cid-b-banned"
    assert by_slot["slot-b"]["status"] == "failed_post_create"

    # Retry MUST NOT spawn a duplicate child
    calls_before_retry = len(create_calls)
    with pytest.raises(ValueError, match="unreconciled post-create failure.*cid-b-banned"):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))
    assert len(create_calls) == calls_before_retry
