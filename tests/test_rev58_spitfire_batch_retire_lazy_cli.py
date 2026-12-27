"""Behavioral tests for Rev-58 Spitfire DX (#2591): batch/positional bus retire & lazy CLI startup."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.bus import retire as retire_mod  # noqa: E402
from fractalpus.bus_cells import retire_cell  # noqa: E402

HEAVY_SUBSYSTEM_PREFIXES: tuple[str, ...] = (
    "sqlite3",
    "fractalpus.arena",
    "fractalpus.arena_v2",
    "fractalpus.exorcist",
    "fractalpus.mcp_server",
    "fractalpus.autopilot",
    "fractalpus.cul",
    "fractalpus.evolution",
    "fractalpus.budget",
    "fractalpus.stigmergic_bus_bridge",
    "fractalpus.bus_cells._deps",
)


def _parse_retire_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd")
    retire_mod.register_retire_commands(sub)
    return ap.parse_args(["retire", *argv])


def _make_fake_org_bus(
    tmp_path: Path,
    *,
    fail_cids: dict[str, Exception] | None = None,
    descendant_errors_by_cid: dict[str, list[dict[str, Any]]] | None = None,
    use_parallel: bool = False,
) -> tuple[types.SimpleNamespace, dict[str, Any]]:
    state: dict[str, Any] = {
        "retire_calls": [],
        "reap_calls": [],
        "warned_cids": [],
        "post_retire_cids": [],
    }
    failures = fail_cids or {}
    desc_errs = descendant_errors_by_cid or {}

    def _warn_non_uuid_cid(cid: str, *, context: str = "") -> None:
        state["warned_cids"].append((cid, context))

    def _retire_conversation_tree(
        target_cid: str,
        *,
        archive: bool = True,
        recursive: bool = True,
        prefix: str = "[SHIFT-ENDED]",
        shifts_dir: str = "",
        repo_root: str = "",
        manifest_path: str = "",
        cascade_active: bool = False,
        exclude_cids: list[str] | None = None,
    ) -> dict[str, Any]:
        state["retire_calls"].append(
            {
                "conversation_id": target_cid,
                "archive": archive,
                "recursive": recursive,
                "prefix": prefix,
                "shifts_dir": shifts_dir,
                "repo_root": repo_root,
                "manifest_path": manifest_path,
                "cascade_active": cascade_active,
                "exclude_cids": list(exclude_cids or []),
            }
        )
        if target_cid in failures:
            raise failures[target_cid]
        res: dict[str, Any] = {
            "conversation_id": target_cid,
            "archived": archive,
            "recursive": recursive,
            "descendants_retired": [],
        }
        if target_cid in desc_errs:
            res["descendant_errors"] = list(desc_errs[target_cid])
        return res

    def _best_effort_reap_orphans(**kwargs: Any) -> None:
        state["reap_calls"].append(dict(kwargs))

    def _parallel_retire_tree(
        cids: list[str],
        fn: Any,
        **_kwargs: Any,
    ) -> list[types.SimpleNamespace]:
        out: list[types.SimpleNamespace] = []
        for cid in cids:
            try:
                val = fn(cid)
                out.append(types.SimpleNamespace(item=cid, ok=True, value=val, error=None))
            except Exception as exc:
                out.append(
                    types.SimpleNamespace(
                        item=cid,
                        ok=False,
                        value=None,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        return out

    pcp_stub = types.SimpleNamespace(
        resolve_shifts_dir=lambda **_kw: tmp_path / "shifts",
    )
    def _resolve_retire_card_metadata(cid: str, **_kwargs: Any) -> dict[str, Any]:
        state["post_retire_cids"].append(cid)
        return {}

    fake_ob = types.SimpleNamespace(
        _warn_non_uuid_cid=_warn_non_uuid_cid,
        retire_conversation_tree=_retire_conversation_tree,
        _best_effort_reap_orphans=_best_effort_reap_orphans,
        parallel_retire_tree=_parallel_retire_tree if use_parallel else None,
        pcp_engine=pcp_stub,
        _resolve_shifts_dir_for_manifest=lambda *_a, **_kw: tmp_path / "shifts",
        _load_shift_cards_map=lambda *_a, **_kw: {},
        _safe_dict=lambda v: v if isinstance(v, dict) else {},
        _make_stigmergic_bridge=lambda *_a, **_kw: None,
        _is_budget_or_leakage_error=lambda _exc: False,
        _rsi_on_retire_closeout=None,
        get_budget_ledger=lambda *_a, **_kw: None,
        _resolve_retire_card_metadata=_resolve_retire_card_metadata,
        _emit_retire_tier_outcome=lambda *_a, **_kw: None,
        _record_role_outcome_event=lambda *_a, **_kw: False,
    )
    return fake_ob, state


def _patch_retire_runtime(
    monkeypatch: pytest.MonkeyPatch,
    fake_ob: types.SimpleNamespace,
    state: dict[str, Any],
) -> None:
    del state
    monkeypatch.delenv("FRACTALPUS_SKIP_AUTO_REAP", raising=False)
    monkeypatch.setattr(retire_mod, "resolve_org_bus", lambda: fake_ob)


def test_batch_retire_cids_space_and_comma_separated_with_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_ob, state = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob, state)

    args = _parse_retire_args(
        [
            "--cids",
            "cid-alpha,cid-beta",
            "cid-gamma",
            "--cids",
            "cid-beta, cid-delta",
            "--repo-root",
            str(tmp_path),
        ]
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["batch"] is True
    assert payload["requested_cids"] == ["cid-alpha", "cid-beta", "cid-gamma", "cid-delta"]
    assert payload["retired_count"] == 4
    assert payload["error_count"] == 0
    assert [r["conversation_id"] for r in payload["retired"]] == [
        "cid-alpha",
        "cid-beta",
        "cid-gamma",
        "cid-delta",
    ]
    assert payload["errors"] == []
    assert payload["summary"]["requested"] == 4
    assert payload["summary"]["retired"] == 4
    assert payload["summary"]["failed"] == 0
    assert payload["summary"]["all_succeeded"] is True
    assert len(state["retire_calls"]) == 4
    assert len(state["reap_calls"]) == 1


def test_positional_single_and_multi_cids_and_backward_compat_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Backward-compatible --conversation-id
    fake_ob, state = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob, state)
    rc_flag = retire_mod.cmd_retire(
        _parse_retire_args(["--conversation-id", "cid-legacy", "--repo-root", str(tmp_path)])
    )
    assert rc_flag == 0
    out_flag = json.loads(capsys.readouterr().out)
    assert out_flag["conversation_id"] == "cid-legacy"
    assert out_flag["archived"] is True

    # 2. Single positional CID matches single-CID ergonomics
    fake_ob2, state2 = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob2, state2)
    rc_pos1 = retire_mod.cmd_retire(
        _parse_retire_args(["cid-pos-solo", "--repo-root", str(tmp_path)])
    )
    assert rc_pos1 == 0
    out_pos1 = json.loads(capsys.readouterr().out)
    assert out_pos1["conversation_id"] == "cid-pos-solo"
    assert len(state2["retire_calls"]) == 1

    # 3. Multiple positional CIDs enter structured batch mode
    fake_ob3, state3 = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob3, state3)
    rc_pos_multi = retire_mod.cmd_retire(
        _parse_retire_args(["cid-p1", "cid-p2", "--repo-root", str(tmp_path)])
    )
    assert rc_pos_multi == 0
    out_multi = json.loads(capsys.readouterr().out)
    assert out_multi["batch"] is True
    assert [r["conversation_id"] for r in out_multi["retired"]] == ["cid-p1", "cid-p2"]
    assert out_multi["summary"]["requested"] == 2
    assert out_multi["summary"]["retired"] == 2
    assert out_multi["summary"]["failed"] == 0

    # 4. Comma-separated positional CIDs also enter batch mode
    fake_ob4, state4 = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob4, state4)
    rc_pos_csv = retire_mod.cmd_retire(
        _parse_retire_args(["cid-c1,cid-c2", "--repo-root", str(tmp_path)])
    )
    assert rc_pos_csv == 0
    out_csv = json.loads(capsys.readouterr().out)
    assert out_csv["batch"] is True
    assert out_csv["requested_cids"] == ["cid-c1", "cid-c2"]


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["--conversation-id", "cid-1", "cid-2"],
        ["--cid", "cid-1", "--cids", "cid-2", "cid-3"],
        ["--cids", "cid-1", "--archive", "cid-2"],
        ["--cids", "cid-1", "--slot", "lane_a"],
        ["cid-1", "--all-completed"],
        ["--cids", " , "],
        [],
    ],
)
def test_conflicting_or_empty_retire_selectors_rejected_cleanly(
    bad_argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_ob, state = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob, state)

    args = _parse_retire_args(bad_argv)
    rc = retire_mod.cmd_retire(args)
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    err_obj = json.loads(captured.err)
    assert "error" in err_obj
    assert state["retire_calls"] == []


@pytest.mark.parametrize("use_parallel", [False, True])
def test_batch_retire_partial_failure_honesty_and_exit_code(
    use_parallel: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_ob, state = _make_fake_org_bus(
        tmp_path,
        fail_cids={"cid-bad": RuntimeError("RPC 404 conversation not found")},
        descendant_errors_by_cid={"cid-desc-warn": [{"cid": "child-1", "error": "timeout"}]},
        use_parallel=use_parallel,
    )
    _patch_retire_runtime(monkeypatch, fake_ob, state)

    args = _parse_retire_args(
        ["--cids", "cid-ok-1", "cid-bad", "cid-ok-2", "cid-desc-warn", "--repo-root", str(tmp_path)]
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 1

    payload = json.loads(capsys.readouterr().out)
    retired_ids = [item["conversation_id"] for item in payload["retired"]]
    assert retired_ids == ["cid-ok-1", "cid-ok-2", "cid-desc-warn"]
    err_ids = [item["conversation_id"] for item in payload["errors"]]
    assert "cid-bad" in err_ids
    assert "cid-desc-warn" in err_ids
    assert payload["summary"]["requested"] == 4
    assert payload["summary"]["retired"] == 3
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["all_succeeded"] is False
    # Post-retire hooks receive ONLY the CIDs that actually retired, never the failed CID.
    assert state["post_retire_cids"] == ["cid-ok-1", "cid-ok-2", "cid-desc-warn"]
    assert payload["post_retire"]["retired_count"] == 3


def test_batch_retire_preserves_flags_and_reexports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert retire_cell.parse_batch_cids(["a,b", "b", "c"]) == ["a", "b", "c"]

    fake_ob, state = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob, state)

    args = _parse_retire_args(
        [
            "--cids",
            "cid-f1",
            "cid-f2",
            "--no-archive",
            "--no-recursive",
            "--no-reap-orphans",
            "--no-worktree-cleanup",
            "--repo-root",
            str(tmp_path),
        ]
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["archive"] is False
    assert payload["summary"]["recursive"] is False
    assert payload["summary"]["reap_orphans"] is False
    assert payload["summary"]["worktree_cleanup"] is False
    assert state["reap_calls"] == []
    assert all(call["archive"] is False and call["recursive"] is False for call in state["retire_calls"])
    assert "worktree_pool_cleanup" not in payload["post_retire"]
    assert payload["post_retire"]["retired_count"] == 2


def test_batch_retire_archive_with_no_reap_orphans_skips_reap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_ob, state = _make_fake_org_bus(tmp_path)
    _patch_retire_runtime(monkeypatch, fake_ob, state)

    args = _parse_retire_args(
        [
            "cid-r1",
            "cid-r2",
            "--archive",
            "--no-reap-orphans",
            "--no-recursive",
            "--repo-root",
            str(tmp_path),
        ]
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["archive"] is True
    assert payload["summary"]["recursive"] is False
    assert payload["summary"]["reap_orphans"] is False
    assert state["reap_calls"] == []
    assert all(call["archive"] is True and call["recursive"] is False for call in state["retire_calls"])


def _probe_cli_isolated(argv: list[str]) -> dict[str, Any]:
    """Run ``fractalpus.cli.main(argv)`` in a fresh isolated subprocess and report import graph + timing."""
    probe_code = "\n".join(
        [
            "import json, sys, time",
            f"sys.path.insert(0, {str(REPO_ROOT)!r})",
            "t0 = time.perf_counter()",
            "import fractalpus.cli as fcli",
            "try:",
            f"    rc = int(fcli.main({argv!r}))",
            "except SystemExit as exc:",
            "    rc = int(exc.code) if isinstance(exc.code, int) else (0 if not exc.code else 2)",
            "elapsed_ms = (time.perf_counter() - t0) * 1000.0",
            f"prefixes = {HEAVY_SUBSYSTEM_PREFIXES!r}",
            "loaded_heavy = sorted(m for m in sys.modules if any(m == p or m.startswith(p + '.') for p in prefixes))",
            "print('__PROBE_JSON__' + json.dumps({'rc': rc, 'elapsed_ms': round(elapsed_ms, 2), 'loaded_heavy': loaded_heavy}), file=sys.stderr)",
            "raise SystemExit(rc)",
        ]
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe_code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    probe_lines = [
        line[len("__PROBE_JSON__") :]
        for line in proc.stderr.splitlines()
        if line.startswith("__PROBE_JSON__")
    ]
    assert probe_lines, f"Missing probe output for {argv}: stderr={proc.stderr!r}"
    meta = json.loads(probe_lines[-1])
    meta["stdout"] = proc.stdout
    meta["stderr"] = "\n".join(
        line for line in proc.stderr.splitlines() if not line.startswith("__PROBE_JSON__")
    )
    meta["proc_rc"] = proc.returncode
    return meta


@pytest.mark.parametrize(
    ("argv", "expected_rc", "expected_snippet"),
    [
        (["--version"], 0, "fractalpus "),
        (["-V"], 0, "fractalpus "),
        (["--help"], 0, "Core Workflow:"),
        (["bus", "status", "--help"], 0, "--summary"),
        (["bus", "retire", "--help"], 0, "--cids"),
        (["bus", "retire", "--dry-run", "--cids", "cid-1,cid-2", "--no-recursive"], 0, '"batch": true'),
        (["bus", "retire", "--cid", "cid-1", "cid-2"], 2, ""),
        (["evolve", "--help"], 0, "shadow-run"),
    ],
)
def test_lazy_cli_startup_avoids_heavy_subsystems_and_stays_fast(
    argv: list[str],
    expected_rc: int,
    expected_snippet: str,
) -> None:
    res = _probe_cli_isolated(argv)
    assert res["proc_rc"] == expected_rc, f"Unexpected rc for {argv}: {res}"
    if expected_snippet:
        assert expected_snippet in res["stdout"], f"Expected {expected_snippet!r} in stdout: {res['stdout']!r}"
    assert res["loaded_heavy"] == [], (
        f"CLI {argv} eagerly imported heavy unrelated subsystems: {res['loaded_heavy']}"
    )
    # Guard against multi-second startup regressions (was ~3.8s-9.5s before Rev-58 lazy fast-path).
    assert res["elapsed_ms"] < 1500.0, f"CLI {argv} startup regression: {res['elapsed_ms']}ms"
