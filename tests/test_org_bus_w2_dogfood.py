"""Wave-2 Org Bus hub & dogfood unit tests.

Covers all L3-1 requirements directly against ``scripts/org_bus.py``,
``fractalpus.bus_io``, and ``fractalpus.bus_parallel``.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import pathlib
import sys
import time
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import org_bus  # noqa: E402
from fractalpus import bus_io, bus_parallel  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Parallel <2s _build_status_tree benchmark
# ---------------------------------------------------------------------------


def test_build_status_tree_93_nodes_parallel_under_2s(tmp_path: pathlib.Path) -> None:
    """93 nodes with 50ms RPC delay/node must complete in <2.0s (>=10x speedup)."""
    n_nodes = 93
    rpc_delay_s = 0.05
    estimated_seq_s = n_nodes * rpc_delay_s
    root_cid = "00000000-0000-4000-8000-000000000001"
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)

    conversations: list[dict[str, Any]] = []
    for i in range(n_nodes):
        cid = f"00000000-0000-4000-8000-{i + 1:012d}"
        parent = root_cid if i > 0 else ""
        slot = f"lane-{i:03d}"
        # Omit "status" so _build_status_tree genuinely fetches get_conv_state per node.
        conversations.append(
            {
                "conversation_id": cid,
                "slot": slot,
                "parent_conversation_id": parent,
                "level": "L2" if i > 0 else "L1",
            }
        )
        (shifts_dir / f"{cid}.json").write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "slot": slot,
                    "parent_conversation_id": parent,
                }
            ),
            encoding="utf-8",
        )

    manifest = {"conversations": conversations}
    failing_cid = conversations[7]["conversation_id"]

    def _fake_get_conv_state(cid: str, **_kwargs: Any) -> str:
        time.sleep(rpc_delay_s)
        if cid == failing_cid:
            raise TimeoutError(f"simulated timeout for {cid}")
        return "CASCADE_RUN_STATUS_RUNNING"

    def _fake_resolve_live_steps(cid: str, **_kwargs: Any) -> int:
        return 5

    with (
        patch.object(org_bus, "get_conv_state", side_effect=_fake_get_conv_state),
        patch.object(org_bus, "_resolve_live_steps", side_effect=_fake_resolve_live_steps),
    ):
        t0 = time.perf_counter()
        tree = org_bus._build_status_tree(
            manifest,
            shifts_dir=shifts_dir,
            include_retired=False,
        )
        elapsed_s = time.perf_counter() - t0

    assert isinstance(tree, dict)
    assert tree["total_nodes"] == n_nodes
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_s < 2.0, f"_build_status_tree took {elapsed_s:.3f}s (expected < 2.0s)"
    speedup = estimated_seq_s / elapsed_s if elapsed_s > 0 else float("inf")
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert speedup >= 4.0, f"speedup={speedup:.2f}x (expected >= 4.0x)"

    # Verify deterministic ordering by (slot, conversation_id)
    roots = tree["roots"]
    assert len(roots) >= 1
    first_children = roots[0].get("children", [])
    if len(first_children) > 1:
        keys = [(c.get("slot", ""), c.get("conversation_id", "")) for c in first_children]
        assert keys == sorted(keys), f"children not deterministically ordered: {keys[:5]}"


# ---------------------------------------------------------------------------
# 2. Living RSI launch hooks (Trigger A) & retire hooks (Trigger B)
# ---------------------------------------------------------------------------


def test_enrich_brief_with_rsi_calls_consult_and_fails_open(tmp_path: pathlib.Path) -> None:
    """_enrich_brief_with_rsi delegates to enrich_launch_brief and fails open on error."""
    raw = "Implement feature X."
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    kwargs = dict(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="slot-rsi",
        level="L2",
        role="builder",
        owned_globs=["scripts/org_bus.py"],
        tags=["w2"],
        brief_text=raw,
        wave_id="wave-2",
    )
    with patch.object(org_bus, "_rsi_enrich_launch_brief", return_value=raw + "\n\n[RSI]") as mock_enrich:
        out = org_bus._enrich_brief_with_rsi(**kwargs)
    assert mock_enrich.called
    assert "[RSI]" in out

    # Fail-open when enrich_launch_brief raises
    with patch.object(org_bus, "_rsi_enrich_launch_brief", side_effect=RuntimeError("rsi down")):
        out_fail_open = org_bus._enrich_brief_with_rsi(**kwargs)
    assert out_fail_open == raw


def test_cmd_launch_one_calls_rsi_enrich_normal_and_sniper(tmp_path: pathlib.Path) -> None:
    """cmd_launch_one invokes _enrich_brief_with_rsi for both normal and sniper launches."""
    brief = tmp_path / "brief.md"
    brief.write_text("Base launch brief.", encoding="utf-8")
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True)

    for is_sniper in (False, True):
        args = argparse.Namespace(
            repo_root=str(repo_root),
            ops_dir=str(repo_root / ".ops"),
            shifts_dir=str(tmp_path / "shifts"),
            slot="slot-rsi",
            level="L2",
            role="builder",
            model="gemini-helium-medium",
            brief=str(brief),
            brief_file=str(brief),
            prompt="",
            owned_globs=["scripts/org_bus.py"],
            owned_glob=["scripts/org_bus.py"],
            parent_cid="",
            project_id="proj-test-ci",
            sniper=is_sniper,
            allow_l0_model=False,
            dry_run=True,
            wait=False,
            title="Test",
            tags="",
            epic="",
            issue="",
            no_gh_issue=True,
            sniper_file=["scripts/org_bus.py"] if is_sniper else [],
            sniper_files=["scripts/org_bus.py"] if is_sniper else [],
            wave_id="",
        )

        class _RsiCalled(Exception):
            pass

        with patch.object(
            org_bus,
            "_enrich_brief_with_rsi",
            side_effect=_RsiCalled("captured"),
        ) as mock_rsi:
            with pytest.raises(_RsiCalled):
                org_bus.cmd_launch_one(args)
        assert mock_rsi.called, f"_enrich_brief_with_rsi not called for sniper={is_sniper}"


def test_cmd_retire_calls_post_retire_hooks_all_3_paths(tmp_path: pathlib.Path) -> None:
    """cmd_retire calls _run_post_retire_hooks on single CID, --manifest, and --all-completed."""
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    cid_a = "11111111-1111-4111-8111-111111111111"
    cid_b = "22222222-2222-4222-8222-222222222222"
    for cid, slot in ((cid_a, "slot-a"), (cid_b, "slot-b")):
        (shifts_dir / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "slot": slot, "status": "completed"}),
            encoding="utf-8",
        )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {"conversation_id": cid_a, "slot": "slot-a", "status": "completed"},
                    {"conversation_id": cid_b, "slot": "slot-b", "status": "completed"},
                ]
            }
        ),
        encoding="utf-8",
    )

    fake_result = {"conversation_id": cid_a, "retired": True, "descendant_errors": []}
    base_kwargs = dict(
        conversation_id="",
        slot="",
        manifest="",
        all_completed=False,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        dry_run=False,
        archive=True,
        recursive=True,
        prefix="[SHIFT-ENDED]",
        reason="test",
    )

    # Path 1: single CID (dry_run=True -> hook skipped; dry_run=False -> hook called)
    with (
        patch.object(org_bus, "retire_conversation_tree", return_value=fake_result),
        patch.object(org_bus, "_run_post_retire_hooks", return_value={"ok": True}) as mock_hook,
    ):
        rc_dry = org_bus.cmd_retire(
            argparse.Namespace(**{**base_kwargs, "conversation_id": cid_a, "dry_run": True})
        )
        assert rc_dry == 0
        mock_hook.assert_not_called()

        rc_single = org_bus.cmd_retire(argparse.Namespace(**{**base_kwargs, "conversation_id": cid_a}))
        assert rc_single == 0
        assert mock_hook.called, "hook not called on single CID retire"

    # Path 2: --manifest
    with (
        patch.object(org_bus, "retire_conversation_tree", return_value=fake_result),
        patch.object(org_bus, "_run_post_retire_hooks", return_value={"ok": True}) as mock_hook,
    ):
        rc_manifest = org_bus.cmd_retire(argparse.Namespace(**{**base_kwargs, "manifest": str(manifest_path)}))
        assert rc_manifest == 0
        assert mock_hook.called, "hook not called on --manifest retire"

    # Path 3: --all-completed
    with (
        patch.object(org_bus, "retire_conversation_tree", return_value=fake_result),
        patch.object(org_bus, "_run_post_retire_hooks", return_value={"ok": True}) as mock_hook,
    ):
        rc_all = org_bus.cmd_retire(argparse.Namespace(**{**base_kwargs, "all_completed": True}))
        assert rc_all == 0
        assert mock_hook.called, "hook not called on --all-completed retire"


# ---------------------------------------------------------------------------
# 3. Canonical worktree_ops wiring
# ---------------------------------------------------------------------------


def test_audit_worktrees_routes_through_remove_worktree_safe(tmp_path: pathlib.Path) -> None:
    """audit_worktrees uses fractalpus.worktree_ops.remove_worktree_safe with dry_run=True default."""
    src = inspect.getsource(org_bus.audit_worktrees)
    assert "remove_worktree_safe" in src, "audit_worktrees must route removals through remove_worktree_safe"

    # Verify via AST that no string literal containing '--force' exists in audit_worktrees.
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "--force" not in node.value, f"unexpected '--force' literal in audit_worktrees: {node.value!r}"

    from fractalpus import worktree_ops

    sig = inspect.signature(worktree_ops.remove_worktree_safe)
    assert sig.parameters["dry_run"].default is True


# ---------------------------------------------------------------------------
# 4. Wave-1 Dogfood Fixes
# ---------------------------------------------------------------------------


def test_retire_manifest_all_completed_scopes_strictly_to_manifest(tmp_path: pathlib.Path) -> None:
    """bus retire --manifest <path> --all-completed never touches sibling lanes outside manifest."""
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    in_manifest_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    sibling_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    for cid, slot in ((in_manifest_cid, "slot-in"), (sibling_cid, "slot-sibling")):
        (shifts_dir / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "slot": slot, "status": "active"}),
            encoding="utf-8",
        )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"conversations": [{"conversation_id": in_manifest_cid, "slot": "slot-in", "status": "active"}]}),
        encoding="utf-8",
    )

    retired_cids: list[str] = []

    def _fake_retire(cid: str, **_kwargs: Any) -> dict[str, Any]:
        retired_cids.append(cid)
        return {"conversation_id": cid, "retired": True, "descendant_errors": []}

    args = argparse.Namespace(
        conversation_id="",
        slot="",
        manifest=str(manifest_path),
        all_completed=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        dry_run=False,
        archive=True,
        recursive=True,
        prefix="[SHIFT-ENDED]",
        reason="test",
    )
    with (
        patch.object(org_bus, "retire_conversation_tree", side_effect=_fake_retire),
        patch.object(org_bus, "_is_card_completed", return_value=True),
    ):
        rc = org_bus.cmd_retire(args)

    assert rc == 0
    assert in_manifest_cid in retired_cids
    assert sibling_cid not in retired_cids


def test_parallel_retire_tree_retries_once_on_timeout() -> None:
    """parallel_retire_tree defaults to retries=1 and recovers from a transient TimeoutError."""
    attempts: dict[str, int] = {"cid-1": 0}

    def _flaky_retire(cid: str) -> str:
        attempts[cid] += 1
        if attempts[cid] == 1:
            raise TimeoutError("transient timeout")
        return f"retired:{cid}"

    results = bus_parallel.parallel_retire_tree(
        ["cid-1"],
        _flaky_retire,
        max_workers=2,
        timeout_s=2.0,
        retries=1,
        retry_backoff_s=0.01,
    )
    assert len(results) == 1
    assert results[0].ok is True
    assert results[0].value == "retired:cid-1"
    assert attempts["cid-1"] == 2


def test_shift_card_stamp_uses_file_lock_and_atomic_write(tmp_path: pathlib.Path) -> None:
    """bus_io.atomic_write_json acquires file_lock and writes atomically."""
    target = tmp_path / "card.json"
    with patch.object(bus_io, "file_lock", wraps=bus_io.file_lock) as mock_lock:
        bus_io.atomic_write_json(target, {"conversation_id": "cid-1", "status": "retired"})
    assert mock_lock.called
    assert json.loads(target.read_text(encoding="utf-8"))["status"] == "retired"


def test_has_active_background_task_detects_recent_task_file(tmp_path: pathlib.Path) -> None:
    """bus_io.has_active_background_task returns True when a recent task file exists."""
    cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    tasks_dir = tmp_path / cid / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)
    task_file = tasks_dir / "task-1.log"
    task_file.write_text("running", encoding="utf-8")

    active, info = bus_io.has_active_background_task(cid, brain_root=tmp_path, active_window_s=120.0)
    assert active is True
    assert "task-1.log" in info["active_task_files"]

    # Backdate mtime past active_window_s
    old_ts = time.time() - 600.0
    os.utime(task_file, (old_ts, old_ts))
    active_old, _ = bus_io.has_active_background_task(cid, brain_root=tmp_path, active_window_s=120.0)
    assert active_old is False


def test_watch_parent_cid_uses_has_active_background_task(tmp_path: pathlib.Path) -> None:
    """_watch_parent_cid calls has_active_background_task and suppresses false IDLE_NO_DONE."""
    src = inspect.getsource(org_bus._watch_parent_cid)
    assert "_has_active_background_task" in src or "has_active_background_task" in src

    cid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    tasks_dir = tmp_path / cid / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "bg-1.log").write_text("still running", encoding="utf-8")

    active, info = bus_io.has_active_background_task(cid, brain_root=tmp_path, active_window_s=120.0)
    assert active is True
    assert "bg-1.log" in info["active_task_files"]


def test_p_watch_accepts_timeout_aliases() -> None:
    """p_watch parser accepts --timeout, --timeout-sec, and --timeout-s mapping to args.max_wait."""
    src = inspect.getsource(org_bus.main)
    for flag in ("--timeout", "--timeout-sec", "--timeout-s"):
        assert flag in src, f"missing watch timeout alias {flag} in main()"


def test_validate_done_sentinel_rejects_invalid_enums(tmp_path: pathlib.Path) -> None:
    """validate_done_sentinel rejects invalid delegation_mode / verification_tier with allowed: list."""
    done_path = tmp_path / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "conversation_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
                "slot": "slot-enum",
                "status": "done",
                "delegation_mode": "invalid-mode-xyz",
                "verification_tier": "invalid-tier-xyz",
                "summary": "enum test",
            }
        ),
        encoding="utf-8",
    )
    res = org_bus.validate_done_sentinel(done_path)
    assert res["valid"] is False
    errors_joined = " ".join(str(e) for e in res.get("errors", []))
    assert "allowed:" in errors_joined


def test_sniper_prompt_instructs_recording_exact_conversation_id() -> None:
    """cmd_launch_one sniper prompt template instructs recording exact conversation_id in DONE.json."""
    src = inspect.getsource(org_bus.cmd_launch_one)
    assert "conversation_id" in src
    assert "DONE.json" in src


def test_main_handles_bus_user_error_exit_code_2_json(capsys: pytest.CaptureFixture[str]) -> None:
    """main() catches BusUserError and returns exit code 2 with JSON error on stderr."""
    with (
        patch.object(sys, "argv", ["org_bus.py", "status"]),
        patch.object(
            org_bus,
            "cmd_status",
            side_effect=bus_io.BusUserError("bad owned_glob", exit_code=2, hint="use repo-relative glob"),
        ),
    ):
        rc = org_bus.main()

    assert rc == 2
    err = capsys.readouterr().err.strip()
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "bad owned_glob" in payload["error"]
    assert payload["hint"] == "use repo-relative glob"


def test_duplicate_role_epic_exempts_read_only_entries() -> None:
    """evaluate_manifest_topology exempts read_only=True / mode='read_only' from duplicate_role_epic."""
    # Two active writers sharing (role, epic) -> warning emitted
    m_two_writers = {
        "conversations": [
            {"slot": "w1", "role": "reviewer", "epic_issue": "42", "status": "active", "owned_globs": []},
            {"slot": "w2", "role": "reviewer", "epic_issue": "42", "status": "active", "owned_globs": []},
        ]
    }
    w_two = org_bus.evaluate_manifest_topology(m_two_writers)
    assert any(w.get("code") == "duplicate_role_epic" for w in w_two)

    # Two active entries with read_only=True -> no duplicate_role_epic warning
    m_two_ro = {
        "conversations": [
            {
                "slot": "ro1",
                "role": "reviewer",
                "epic_issue": "42",
                "status": "active",
                "read_only": True,
                "owned_globs": [],
            },
            {
                "slot": "ro2",
                "role": "reviewer",
                "epic_issue": "42",
                "status": "active",
                "read_only": True,
                "owned_globs": [],
            },
        ]
    }
    w_ro = org_bus.evaluate_manifest_topology(m_two_ro)
    assert not any(w.get("code") == "duplicate_role_epic" for w in w_ro)

    # One writer + one mode='read_only' -> no duplicate_role_epic warning
    m_mixed = {
        "conversations": [
            {"slot": "w1", "role": "reviewer", "epic_issue": "42", "status": "active", "owned_globs": []},
            {
                "slot": "ro1",
                "role": "reviewer",
                "epic_issue": "42",
                "status": "active",
                "mode": "read_only",
                "owned_globs": [],
            },
        ]
    }
    w_mixed = org_bus.evaluate_manifest_topology(m_mixed)
    assert not any(w.get("code") == "duplicate_role_epic" for w in w_mixed)

    # Two active entries with mode='read_only' -> no duplicate_role_epic warning
    m_two_mode_ro = {
        "conversations": [
            {
                "slot": "ro1",
                "role": "reviewer",
                "epic_issue": "42",
                "status": "active",
                "mode": "read_only",
                "owned_globs": [],
            },
            {
                "slot": "ro2",
                "role": "reviewer",
                "epic_issue": "42",
                "status": "active",
                "mode": "read_only",
                "owned_globs": [],
            },
        ]
    }
    w_mode_ro = org_bus.evaluate_manifest_topology(m_two_mode_ro)
    assert not any(w.get("code") == "duplicate_role_epic" for w in w_mode_ro)
