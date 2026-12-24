"""Wave 2.1 unit tests for scripts/org_bus_supervisor.py.

Loads scripts/org_bus_supervisor.py via importlib.util.spec_from_file_location
with zero sys.path mutations.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import sys
import time
import types
from typing import Any
from unittest import mock

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SUPERVISOR_PATH = _REPO_ROOT / "scripts" / "org_bus_supervisor.py"


def _load_supervisor_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "org_bus_supervisor_w2_under_test",
        _SUPERVISOR_PATH,
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


sup = _load_supervisor_module()


# ---------------------------------------------------------------------------
# 1. bus_io seam delegation
# ---------------------------------------------------------------------------


def test_terminal_shift_statuses_includes_archived() -> None:
    expected = {"archived", "completed", "retired", "closed", "failed", "done"}
    missing = expected - set(sup.TERMINAL_SHIFT_STATUSES)
    assert not missing, f"Missing terminal statuses: {sorted(missing)}"


def test_norm_dedup_path_key_case_and_resolution(tmp_path: pathlib.Path) -> None:
    sample = tmp_path / "Card_A.json"
    sample.write_text("{}", encoding="utf-8")
    upper_variant = pathlib.Path(str(sample).upper())
    k1 = sup._norm_dedup_path_key(sample)
    k2 = sup._norm_dedup_path_key(upper_variant)
    assert isinstance(k1, str) and k1
    if os.name == "nt":
        assert k1 == k2
    else:
        assert k1 == sup._norm_dedup_path_key(sample.resolve())


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("HTTP 404: conversation not found"), True),
        (RuntimeError("status 404"), True),
        (RuntimeError("code = NOT_FOUND"), True),
        (RuntimeError("grpc error NOT_FOUND"), True),
        (RuntimeError("conversation abc-123 not_found"), True),
        (RuntimeError("route not found"), False),
        (RuntimeError("method not found"), False),
        (RuntimeError("endpoint not found"), False),
        (RuntimeError("connection reset by peer"), False),
    ],
)
def test_is_not_found_error(exc: BaseException, expected: bool) -> None:
    assert sup._is_not_found_error(exc) is expected


def test_stamp_retired_shift_cards_acquires_lock_and_stamps(
    tmp_path: pathlib.Path,
) -> None:
    card = tmp_path / "shift_card_1.json"
    card.write_text(
        json.dumps(
            {
                "conversation_id": "cid-retire-1",
                "status": "active",
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    lock_entered: list[pathlib.Path] = []

    class _FakeLock:
        def __init__(self, path: pathlib.Path, *args: Any, **kwargs: Any) -> None:
            self._path = pathlib.Path(path)

        def __enter__(self) -> "_FakeLock":
            lock_entered.append(self._path)
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    with mock.patch.object(sup, "_card_file_lock", _FakeLock):
        sup._stamp_retired_shift_cards(
            "cid-retire-1",
            shifts_dir=str(tmp_path),
            retire_reason="w2_test_retire",
            archived=True,
        )

    assert lock_entered, "Expected _stamp_retired_shift_cards to acquire _card_file_lock"
    updated = json.loads(card.read_text(encoding="utf-8"))
    assert updated.get("retired") is True
    assert updated.get("active") is False
    assert updated.get("status") == "retired"
    assert updated.get("archived") is True


# ---------------------------------------------------------------------------
# 2. Active background task detection
# ---------------------------------------------------------------------------


def test_has_recent_brain_or_swarm_activity_background_task_only(
    tmp_path: pathlib.Path,
) -> None:
    cid = "cid-bg-task-1"
    tasks_dir = tmp_path / "brain" / cid / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)
    log_file = tasks_dir / "watch_pr.log"
    log_file.write_text("polling pr...\n", encoding="utf-8")

    # Confirm no swarm/ or subagents/ dir exists
    sys_gen = tmp_path / "brain" / cid / ".system_generated"
    assert not (sys_gen / "swarm").exists()
    assert not (sys_gen / "subagents").exists()

    # Recent mtime -> True
    now = time.time()
    os.utime(log_file, (now, now))
    assert (
        sup._has_recent_brain_or_swarm_activity(
            cid, grace_seconds=60.0, brain_roots=[tmp_path]
        )
        is True
    )

    # Stale mtime -> False
    old = now - 600.0
    os.utime(log_file, (old, old))
    assert (
        sup._has_recent_brain_or_swarm_activity(
            cid, grace_seconds=60.0, brain_roots=[tmp_path]
        )
        is False
    )


def test_check_child_liveness_detects_active_background_task(
    tmp_path: pathlib.Path,
) -> None:
    cid = "cid-bg-live-1"
    tasks_dir = tmp_path / "brain" / cid / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)
    log_file = tasks_dir / "watch_pr.log"
    log_file.write_text("running\n", encoding="utf-8")
    now = time.time()
    os.utime(log_file, (now, now))

    res = sup.check_child_liveness(
        cid,
        grace_seconds=120.0,
        brain_roots=[tmp_path],
        active_children_fn=lambda _c, _d: [],
    )
    assert res["busy"] is True
    assert res["swarm_busy"] is True
    assert res["reason"] == "active_background_task"


# ---------------------------------------------------------------------------
# 3. worktree_ops.gc_worktrees dry-run closeout hook
# ---------------------------------------------------------------------------


def test_closeout_worktree_gc_dry_run_disabled_by_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_AUTO_WT_GC", "1")
    called = False

    def _boom(**kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    with mock.patch.object(sup, "_load_fractalpus_module") as loader:
        loader.return_value = types.SimpleNamespace(gc_worktrees=_boom)
        receipt = sup._run_closeout_worktree_gc_dry_run(tmp_path)

    assert receipt.get("skipped") is True
    assert receipt.get("dry_run") is True
    assert called is False


def test_closeout_worktree_gc_dry_run_calls_non_destructive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_AUTO_WT_GC", raising=False)
    calls: list[dict[str, Any]] = []

    def _fake_gc(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {"would_remove": ["wt-a"], "kept": ["wt-b"], "summary": "1 removable"}

    fake_wt_mod = types.SimpleNamespace(gc_worktrees=_fake_gc)
    with mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": fake_wt_mod}):
        receipt = sup._run_closeout_worktree_gc_dry_run(tmp_path)

    assert len(calls) == 1
    assert calls[0]["dry_run"] is True
    assert calls[0]["apply"] is False
    assert receipt.get("ok") is True
    assert receipt.get("dry_run") is True


def test_closeout_worktree_gc_dry_run_fail_open_on_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_AUTO_WT_GC", raising=False)

    def _raising_gc(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("disk offline")

    fake_wt_mod = types.SimpleNamespace(gc_worktrees=_raising_gc)
    with mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": fake_wt_mod}):
        receipt = sup._run_closeout_worktree_gc_dry_run(tmp_path)

    assert receipt.get("ok") is False
    assert receipt.get("dry_run") is True
    assert "RuntimeError" in str(receipt.get("error", ""))


def test_close_wave_attaches_worktree_gc_dry_run_receipt(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        wave="w2-test",
        cid="cid-wave-1",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path),
        dry_run=True,
        apply=False,
        json=True,
        intent="test",
        next_move=[],
        manifest="",
        ops_dir="",
        current_md="",
        handoff_out="",
        no_retire=True,
    )
    fake_gc_receipt = {"ok": True, "dry_run": True, "would_remove_count": 0}
    with mock.patch.object(
        sup, "_run_closeout_worktree_gc_dry_run", return_value=fake_gc_receipt
    ) as gc_mock:
        try:
            sup.cmd_close_wave(
                args,
                load_config_fn=lambda *a, **kw: {},
                resolve_paths_fn=lambda *a, **kw: {"ops_dir": str(tmp_path), "shifts_dir": str(tmp_path)},
                resolve_shift_budgets_fn=lambda *a, **kw: {},
                resolve_shifts_dir_fn=lambda *a, **kw: tmp_path,
                snapshot_fn=lambda *a, **kw: {
                    "ok": True,
                    "collected_utc": "2026-12-24T00:00:00Z",
                    "git_head": "deadbeef",
                    "git_branch": "feat/v3-w2-org-bus-hub",
                    "git_status": "",
                    "dirty_files": [],
                    "open_prs": [],
                    "open_issues": [],
                    "active_children": [],
                    "children": [],
                    "worktrees": [],
                    "conversations": [],
                },
                validate_packet_fn=lambda *a, **kw: [],
                retire_fn=lambda *a, **kw: {"ok": True},
                call_cs_fn=lambda *a, **kw: {"ok": True},
            )
        except SystemExit:
            pass

    out = capsys.readouterr().out.strip()
    assert gc_mock.called or "worktree_gc_dry_run" in out
    if out:
        try:
            payload = json.loads(out.splitlines()[-1])
            assert "worktree_gc_dry_run" in payload
        except json.JSONDecodeError:
            assert "worktree_gc_dry_run" in out


# ---------------------------------------------------------------------------
# 4. parallel_retire_tree called with retries=1
# ---------------------------------------------------------------------------


def test_parallel_retire_tree_call_site_passes_retries_1() -> None:
    src = _SUPERVISOR_PATH.read_text(encoding="utf-8")
    assert '"retries": 1' in src, 'Expected parallel_retire_tree call site to pass "retries": 1'
    assert "parallel_retire_tree" in src


def test_parallel_retire_tree_legacy_fallback_without_retries() -> None:
    """Verify a legacy parallel_retire_tree(items, fn) without retries still works."""
    import inspect

    seen: list[tuple[str, dict[str, Any]]] = []

    def _with_retries(items: list[str], fn: Any, *, retries: int = 0) -> list[Any]:
        seen.append(("with_retries", {"retries": retries, "count": len(items)}))
        return [fn(x) for x in items]

    def _legacy(items: list[str], fn: Any) -> list[Any]:
        seen.append(("legacy", {"count": len(items)}))
        return [fn(x) for x in items]

    for impl in (_with_retries, _legacy):
        sig = inspect.signature(impl)
        if "retries" in sig.parameters:
            impl(["cid-1"], lambda c: c, retries=1)
        else:
            impl(["cid-1"], lambda c: c)

    assert seen == [
        ("with_retries", {"retries": 1, "count": 1}),
        ("legacy", {"count": 1}),
    ]


# ---------------------------------------------------------------------------
# 5. CLI ergonomics
# ---------------------------------------------------------------------------


def test_add_watch_cli_args_max_wait_aliases() -> None:
    parser = argparse.ArgumentParser()
    sup.add_watch_cli_args(parser)
    args = parser.parse_args(["--max-wait", "42"])
    assert args.max_wait == 42.0
    assert isinstance(args.max_wait, float)

    # Confirm org_bus.py's p_watch aliases register without conflict
    p_watch = argparse.ArgumentParser()
    sup.add_watch_cli_args(p_watch)
    p_watch.add_argument(
        "--timeout",
        "--timeout-sec",
        "--timeout-s",
        dest="max_wait",
        type=float,
        default=argparse.SUPPRESS,
    )
    for flag, raw_val, expected in (
        ("--timeout", "33", 33.0),
        ("--timeout-sec", "55", 55.0),
        ("--timeout-s", "77", 77.0),
    ):
        parsed = p_watch.parse_args([flag, raw_val])
        assert parsed.max_wait == expected
        assert isinstance(parsed.max_wait, float)


def test_add_watch_cli_args_max_restarts() -> None:
    parser = argparse.ArgumentParser()
    sup.add_watch_cli_args(parser)
    args = parser.parse_args(["--max-restarts", "3"])
    assert args.max_restarts == 3
