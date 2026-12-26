"""Behavioral tests for R47-5B disk-aware worktree pool, cones, card hints, retire cleanup, and close-wave consolidation wiring."""
from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
from fractalpus.bus import launch as launch_mod  # noqa: E402
from fractalpus.bus import retire as retire_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.delenv("FRACTALPUS_DISABLE_WORKTREE_POOL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SKIP_AUTO_REAP", raising=False)
    monkeypatch.setenv("FRACTALPUS_SKIP_AUTO_REAP", "1")
    for key in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_BANNED_MODELS",
        "PLUGIN_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


def _write_repo_config(repo: Path, data: dict[str, Any] | None = None) -> Path:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg = data or {
        "antigravity_project_id": "proj-r47-5b",
        "github": {"repo": "acme/demo-app", "enforce_issue_binding": False},
    }
    cfg_path = ops / "fractalpus.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg_path


def _install_fake_worktree_pool(
    monkeypatch: pytest.MonkeyPatch,
    *,
    plan_override: dict[str, Any] | None = None,
    cleanup_return: dict[str, Any] | None = None,
    cleanup_raises: BaseException | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"resolve_calls": [], "cleanup_calls": []}

    mod = types.ModuleType("fractalpus.bus.worktree_pool")

    def resolve_worktree_pool_plan(
        repo_root: str | Path,
        *,
        slot: str = "default",
        worker_id: str = "",
        execution_id: str = "",
    ) -> dict[str, Any]:
        state["resolve_calls"].append(
            {
                "repo_root": str(repo_root),
                "slot": slot,
                "worker_id": worker_id,
                "execution_id": execution_id,
            }
        )
        if plan_override is not None:
            return dict(plan_override)
        return {
            "repo_volume": "D:\\",
            "selected_volume": "E:\\",
            "spilled_over": True,
            "worktree_root": "E:\\wt_pool",
            "worktree_path": f"E:\\wt_pool\\{slot}",
            "shared_cargo_target_dir": "E:\\wt_pool\\cargo_target",
            "blood_cache_dir": f"E:\\wt_pool\\blood\\{slot}",
            "blood_db_path": f"E:\\wt_pool\\blood\\{slot}\\blood.sqlite",
            "env_vars": {
                "CARGO_TARGET_DIR": "E:\\wt_pool\\cargo_target",
                "BLOOD_CACHE_DIR": f"E:\\wt_pool\\blood\\{slot}",
                "BLOOD_DB_PATH": f"E:\\wt_pool\\blood\\{slot}\\blood.sqlite",
            },
        }

    def cleanup_retired_lanes(
        repo_root: str | Path,
        *,
        retired_cids: list[str] | tuple[str, ...] = (),
        slots: list[str] | tuple[str, ...] = (),
        cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        ops_dir: Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        state["cleanup_calls"].append(
            {
                "repo_root": str(repo_root),
                "retired_cids": list(retired_cids),
                "slots": list(slots),
                "cards": list(cards),
                "ops_dir": str(ops_dir) if ops_dir else None,
                "dry_run": dry_run,
            }
        )
        if cleanup_raises is not None:
            raise cleanup_raises
        return cleanup_return or {"ok": True, "removed": len(retired_cids)}

    mod.resolve_worktree_pool_plan = resolve_worktree_pool_plan  # type: ignore[attr-defined]
    mod.cleanup_retired_lanes = cleanup_retired_lanes  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.worktree_pool", mod)
    return state


def _install_fake_card_hints(
    monkeypatch: pytest.MonkeyPatch,
    *,
    prune_raises: BaseException | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"register_calls": [], "prune_calls": []}

    mod = types.ModuleType("fractalpus.infra.card_hints")

    def register_card_hint(**kwargs: Any) -> None:
        state["register_calls"].append(kwargs)

    def prune_card_hints(conversation_ids: list[str] | tuple[str, ...]) -> int:
        state["prune_calls"].append(list(conversation_ids))
        if prune_raises is not None:
            raise prune_raises
        return len(conversation_ids)

    def lookup_card_hint(conversation_id: str, **kwargs: Any) -> dict[str, Any] | None:
        _ = (conversation_id, kwargs)
        return None

    def resolve_card_hints_path(**kwargs: Any) -> Path:
        _ = kwargs
        return Path("card_hints.json")

    mod.CARD_HINTS_PATH_ENV = "FRACTALPUS_CARD_HINTS_PATH"  # type: ignore[attr-defined]
    mod.register_card_hint = register_card_hint  # type: ignore[attr-defined]
    mod.prune_card_hints = prune_card_hints  # type: ignore[attr-defined]
    mod.lookup_card_hint = lookup_card_hint  # type: ignore[attr-defined]
    mod.resolve_card_hints_path = resolve_card_hints_path  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.infra.card_hints", mod)
    return state


def _install_fake_disk_guard(
    monkeypatch: pytest.MonkeyPatch,
    status_by_prefix: dict[str, str],
    default_status: str = "ok",
) -> list[str]:
    checked: list[str] = []

    class _FakeDG:
        @staticmethod
        def check_disk_space(path: Path | str, warn_gb: float | None = None, block_gb: float | None = None) -> dict[str, Any]:
            s = str(path)
            checked.append(s)
            status = default_status
            for prefix, st in status_by_prefix.items():
                if s.lower().startswith(prefix.lower()):
                    status = st
                    break
            return {
                "status": status,
                "checked_path": s,
                "free_gb": 1.0 if status == "block" else 100.0,
                "warn_gb": warn_gb or 20.0,
                "block_gb": block_gb or 5.0,
                "recommended_cargo_target_dir": "E:\\cargo_target",
            }

    real_dg = org_bus._disk_guard
    if real_dg is not None:
        monkeypatch.setattr(real_dg, "check_disk_space", _FakeDG.check_disk_space)
    else:
        raise AssertionError("org_bus._disk_guard is None; cannot install fake check_disk_space")
    return checked


def _make_fake_call_cs(counter: dict[str, int] | None = None, captured_prompts: list[str] | None = None):
    state = counter if counter is not None else {"n": 0}

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        assert method == "CreateConversation"
        state["n"] += 1
        cid = f"cid-r47-{state['n']}"
        if captured_prompts is not None:
            prompt_blocks = payload.get("prompt") or []
            if prompt_blocks and isinstance(prompt_blocks[0], dict):
                captured_prompts.append(str(prompt_blocks[0].get("text") or ""))
        return {
            "conversation": {
                "id": cid,
                "model": payload.get("model", ""),
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
        }

    return fake_call_cs


def _read_capability_ledger(repo: Path) -> list[dict[str, Any]]:
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    rows = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# 1. worktree_pool spillover wiring in cmd_launch and cmd_launch_one
# ---------------------------------------------------------------------------


def test_launch_one_wires_worktree_pool_into_brief_registry_card_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    pool_state = _install_fake_worktree_pool(monkeypatch)
    _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    prompts: list[str] = []
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs(captured_prompts=prompts))

    brief = tmp_path / "brief.md"
    brief.write_text("# Task\nBuild feature.\n", encoding="utf-8")
    out_dir = tmp_path / "out_one"
    shifts_dir = tmp_path / "shifts"
    registry = tmp_path / "registry.json"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_pool",
            "--title",
            "L2 Pool Test",
            "--level",
            "L2",
            "--role",
            "builder",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(out_dir),
            "--registry-json",
            str(registry),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert pool_state["resolve_calls"], "expected resolve_worktree_pool_plan to be called"
    assert "[worktree-pool]" in captured.err
    assert "E:\\" in captured.err

    # Rendered brief contains pool metadata
    assert len(prompts) == 1
    assert "CARGO_TARGET_DIR" in prompts[0]
    assert "E:\\wt_pool\\cargo_target" in prompts[0]
    assert "BLOOD_CACHE_DIR" in prompts[0]
    assert "E:\\wt_pool\\blood\\l2_pool" in prompts[0]
    assert "blood_db_path" in prompts[0]
    assert "E:\\" in prompts[0]

    # Registry record contains worktree_pool metadata
    reg_data = json.loads(registry.read_text(encoding="utf-8"))
    rec = reg_data["conversations"][0]
    assert rec["worktree_pool"]["selected_volume"] == "E:\\"
    assert rec["worktree_pool"]["spilled_over"] is True
    assert rec["worktree_pool"]["shared_cargo_target_dir"] == "E:\\wt_pool\\cargo_target"
    assert rec["worktree_pool"]["blood_cache_dir"] == "E:\\wt_pool\\blood\\l2_pool"
    assert rec["worktree_pool"]["blood_db_path"] == "E:\\wt_pool\\blood\\l2_pool\\blood.sqlite"

    # Persisted pcp_card.json contains worktree_pool metadata
    card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
    assert card["worktree_pool"]["selected_volume"] == "E:\\"
    assert card["worktree_pool"]["blood_cache_dir"] == "E:\\wt_pool\\blood\\l2_pool"


@pytest.mark.parametrize("disable_mode", ["flag", "env"])
def test_launch_one_respects_no_worktree_pool_flag_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    disable_mode: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    pool_state = _install_fake_worktree_pool(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    prompts: list[str] = []
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs(captured_prompts=prompts))

    brief = tmp_path / "brief.md"
    brief.write_text("# Task\nNo pool.\n", encoding="utf-8")
    out_dir = tmp_path / f"out_{disable_mode}"
    shifts_dir = tmp_path / f"shifts_{disable_mode}"
    registry = tmp_path / f"reg_{disable_mode}.json"

    argv = [
        "org_bus.py",
        "launch-one",
        "--slot",
        f"l2_nopool_{disable_mode}",
        "--title",
        "No Pool Test",
        "--level",
        "L2",
        "--role",
        "builder",
        "--brief-file",
        str(brief),
        "--output-dir",
        str(out_dir),
        "--registry-json",
        str(registry),
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-gh-issue",
        "--no-jev",
        "--no-auto-overlay",
    ]
    if disable_mode == "flag":
        argv.append("--no-worktree-pool")
    else:
        monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_POOL", "1")

    monkeypatch.setattr(sys, "argv", argv)
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert pool_state["resolve_calls"] == []
    assert "[worktree-pool]" not in captured.err
    assert "CARGO_TARGET_DIR" not in prompts[0]
    reg_data = json.loads(registry.read_text(encoding="utf-8"))
    assert "worktree_pool" not in reg_data["conversations"][0]


def test_cmd_launch_wires_worktree_pool_and_respects_disable_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    pool_state = _install_fake_worktree_pool(monkeypatch)
    _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    prompts: list[str] = []
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs(captured_prompts=prompts))

    brief = tmp_path / "brief.md"
    brief.write_text("# Lane Brief\n", encoding="utf-8")
    out_dir = tmp_path / "lane_out"
    shifts_dir = tmp_path / "shifts"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_a",
                        "title": "Lane A",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(out_dir),
                        "no_gh_issue": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert pool_state["resolve_calls"]
    assert "[worktree-pool]" in captured.err
    assert "E:\\wt_pool\\cargo_target" in prompts[0]
    assert "BLOOD_CACHE_DIR" in prompts[0]

    updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    lane_rec = updated_manifest["conversations"][0]
    assert lane_rec["worktree_pool"]["selected_volume"] == "E:\\"
    assert lane_rec["worktree_pool"]["spilled_over"] is True

    card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
    assert card["worktree_pool"]["selected_volume"] == "E:\\"
    assert card["worktree_pool"]["blood_db_path"] == "E:\\wt_pool\\blood\\lane_a\\blood.sqlite"

    # Now verify --no-worktree-pool skips pool resolution on cmd_launch
    pool_state["resolve_calls"].clear()
    manifest_disabled = tmp_path / "manifest_disabled.json"
    out_dir_2 = tmp_path / "lane_out_2"
    manifest_disabled.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_b",
                        "title": "Lane B",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(out_dir_2),
                        "no_gh_issue": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_disabled),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
            "--no-worktree-pool",
        ],
    )
    rc2 = org_bus.main()
    captured2 = capsys.readouterr()
    assert rc2 == 0
    assert pool_state["resolve_calls"] == []
    assert "[worktree-pool]" not in captured2.err
    lane_b = json.loads(manifest_disabled.read_text(encoding="utf-8"))["conversations"][0]
    assert "worktree_pool" not in lane_b


# ---------------------------------------------------------------------------
# 2. _enforce_prelaunch_disk_guard multi-drive spillover vs fail-closed
# ---------------------------------------------------------------------------


def test_disk_guard_allows_spillover_to_distinct_ok_volume(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block", "E:": "ok"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "E:\\",
        "spilled_over": True,
        "shared_cargo_target_dir": "E:\\wt_pool\\cargo_target",
        "blood_cache_dir": "E:\\wt_pool\\blood",
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is True
    assert report is not None
    assert "[worktree-pool] SPILLOVER WARNING:" in captured.err
    assert "E:\\" in captured.err


def test_disk_guard_fails_closed_when_all_volumes_blocked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block", "E:": "block"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "E:\\",
        "spilled_over": True,
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is False
    assert report is not None
    assert report["status"] == "block"
    assert "disk_space_below_block_threshold" in captured.err


def test_disk_guard_fails_closed_when_spillover_volume_not_distinct(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "D:\\same_drive_pool",
        "spilled_over": False,
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is False
    assert report is not None
    assert "disk_space_below_block_threshold" in captured.err


def test_launch_one_exits_2_when_disk_guard_blocks_all_volumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _install_fake_disk_guard(monkeypatch, {}, default_status="block")
    _install_fake_worktree_pool(monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_text("# Blocked\n", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_blocked",
            "--title",
            "Blocked",
            "--brief-file",
            str(brief),
            "--repo-root",
            str(repo),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 2


# ---------------------------------------------------------------------------
# 3. Pre-flight architect_cones + capability_ledger.jsonl events
# ---------------------------------------------------------------------------


def test_cmd_launch_runs_architect_cones_and_records_capability_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _install_fake_worktree_pool(monkeypatch)
    _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    cones_calls: list[dict[str, Any]] = []
    fake_cones_mod = types.ModuleType("fractalpus.architect.ast_conflict_cones")

    def analyze_conflict_cones(
        repo_root: Path,
        lanes_spec: list[dict[str, Any]],
        *,
        exclude_tests: bool = True,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        cones_calls.append({"repo_root": str(repo_root), "lanes": lanes_spec, "max_depth": max_depth})
        return {
            "lanes_analyzed": len(lanes_spec),
            "safe_for_parallel_dispatch": True,
            "max_risk_score": 0.12,
            "overall_risk_band": "low",
            "direct_glob_overlaps": [],
            "cross_lane_symbol_edges": [{"from": "a", "to": "b"}],
            "summary": "2 lanes analyzed; low risk",
        }

    fake_cones_mod.analyze_conflict_cones = analyze_conflict_cones  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.architect.ast_conflict_cones", fake_cones_mod)

    # Keep conflict_cone_warnings intact alongside architect_cones (no private helper mock)
    brief = tmp_path / "brief.md"
    brief.write_text("# Cones Brief\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    manifest_path = tmp_path / "manifest_cones.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_one",
                        "title": "Lane One",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(tmp_path / "out_one"),
                        "owned_globs": ["src/alpha.py"],
                        "no_gh_issue": True,
                    },
                    {
                        "slot": "lane_two",
                        "title": "Lane Two",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(tmp_path / "out_two"),
                        "owned_globs": ["src/beta.py"],
                        "no_gh_issue": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert len(cones_calls) == 1
    assert len(cones_calls[0]["lanes"]) == 2

    # Last JSON line on stdout is summary_payload
    json_lines = [ln for ln in captured.out.splitlines() if ln.strip().startswith("{")]
    assert json_lines
    summary = json.loads(json_lines[-1])
    assert isinstance(summary.get("conflict_cone_warnings", []), list)
    assert summary["architect_cones"]["lanes_analyzed"] == 2
    assert summary["architect_cones"]["safe_for_parallel_dispatch"] is True
    assert summary["architect_cones"]["cross_lane_symbol_edges_count"] == 1
    assert summary["architect_cones"]["overall_risk_band"] == "low"

    # Both architect_cones and worktree_pool emit invoked + effective events
    events = _read_capability_ledger(repo)
    stages_by_cap: dict[str, set[str]] = {}
    for ev in events:
        cap_id = str(ev.get("capability_id") or "")
        stage = str(ev.get("stage") or "")
        stages_by_cap.setdefault(cap_id, set()).add(stage)
    assert {"invoked", "effective"}.issubset(stages_by_cap.get("architect_cones", set()))
    assert {"invoked", "effective"}.issubset(stages_by_cap.get("worktree_pool", set()))


# ---------------------------------------------------------------------------
# 4. --no-central-index registers card hint without writing central shifts dir
# ---------------------------------------------------------------------------


def test_launch_one_no_central_index_registers_hint_without_primary_shift_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _install_fake_worktree_pool(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    brief = tmp_path / "brief.md"
    brief.write_text("# Hint Brief\n", encoding="utf-8")
    custom_out = tmp_path / "custom_out"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_hint",
            "--title",
            "Hint Test",
            "--level",
            "L2",
            "--role",
            "builder",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(custom_out),
            "--repo-root",
            str(repo),
            "--no-central-index",
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert (custom_out / "pcp_card.json").is_file()
    primary_shifts = repo / ".ops" / "shifts"
    assert not list(primary_shifts.glob("cid-r47-*.json")) if primary_shifts.exists() else True

    assert len(hints_state["register_calls"]) == 1
    call = hints_state["register_calls"][0]
    assert call["conversation_id"] == "cid-r47-1"
    assert call["no_central_index"] is True
    assert call["output_dir"] == str(custom_out)
    assert Path(call["card_path"]) == custom_out / "pcp_card.json"


def test_launch_no_central_index_registers_hint_without_primary_shift_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _install_fake_worktree_pool(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    brief = tmp_path / "brief.md"
    brief.write_text("# Hint Batch Brief\n", encoding="utf-8")
    custom_out = tmp_path / "batch_custom_out"
    manifest_path = tmp_path / "manifest_hint.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_hint",
                        "title": "Lane Hint",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(custom_out),
                        "no_gh_issue": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--no-central-index",
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert (custom_out / "pcp_card.json").is_file()
    primary_shifts = repo / ".ops" / "shifts"
    assert not list(primary_shifts.glob("cid-r47-*.json")) if primary_shifts.exists() else True

    assert len(hints_state["register_calls"]) == 1
    assert hints_state["register_calls"][0]["no_central_index"] is True
    assert hints_state["register_calls"][0]["output_dir"] == str(custom_out)


def test_launch_sniper_parser_accepts_no_central_index_and_no_worktree_pool() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    launch_mod.register_launch_commands(sub, org_bus_mod=org_bus)
    ns = parser.parse_args(
        [
            "launch-sniper",
            "--slot",
            "sniper_1",
            "--title",
            "Quick Fix",
            "--brief-file",
            "brief.md",
            "--sniper-file",
            "src/a.py",
            "--no-central-index",
            "--no-worktree-pool",
        ]
    )
    assert ns.no_central_index is True
    assert ns.no_worktree_pool is True
    assert ns.sniper is True


# ---------------------------------------------------------------------------
# 5. cmd_retire cleanup_retired_lanes + prune_card_hints across all modes
# ---------------------------------------------------------------------------


def _seed_shift_card(
    shifts_dir: Path,
    cid: str,
    slot: str,
    *,
    completed: bool = True,
) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    run_dir = shifts_dir.parent / "runs" / slot
    run_dir.mkdir(parents=True, exist_ok=True)
    done_path = run_dir / "DONE.json"
    deliverable_path = run_dir / "deliverable.md"
    deliverable_path.write_text("# Done\n", encoding="utf-8")
    if completed:
        done_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "slot": slot,
                    "level": "L2",
                    "role": "builder",
                    "status": "completed",
                    "conversation_id": cid,
                    "deliverable_path": str(deliverable_path),
                    "completed_utc": "2026-12-26T00:00:00Z",
                    "gh_issue_updated": True,
                }
            ),
            encoding="utf-8",
        )
    card = {
        "conversation_id": cid,
        "slot": slot,
        "title": f"Task {slot}",
        "level": "L2",
        "role": "builder",
        "retired": False,
        "active": True,
        "done_sentinel": str(done_path),
    }
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card_path


@pytest.mark.parametrize("mode", ["cid", "slot", "manifest", "all_completed"])
def test_cmd_retire_invokes_worktree_cleanup_and_hint_prune_all_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "11111111-1111-4111-8111-111111111111"
    _seed_shift_card(shifts_dir, cid, "slot_retire", completed=True)

    pool_state = _install_fake_worktree_pool(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)

    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )

    manifest_path = tmp_path / "retire_manifest.json"
    manifest_path.write_text(
        json.dumps({"conversations": [{"slot": "slot_retire", "conversation_id": cid}]}),
        encoding="utf-8",
    )

    argv = [
        "org_bus.py",
        "retire",
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-jev",
    ]
    if mode == "cid":
        argv += ["--cid", cid]
    elif mode == "slot":
        argv += ["--slot", "slot_retire"]
    elif mode == "manifest":
        argv += ["--manifest", str(manifest_path)]
    elif mode == "all_completed":
        argv += ["--all-completed"]

    monkeypatch.setattr(sys, "argv", argv)
    rc = org_bus.main()
    assert rc == 0

    assert len(pool_state["cleanup_calls"]) == 1
    assert cid in pool_state["cleanup_calls"][0]["retired_cids"]
    if mode == "slot":
        assert pool_state["cleanup_calls"][0]["slots"] == ["slot_retire"]
    assert len(hints_state["prune_calls"]) == 1
    assert hints_state["prune_calls"][0] == [cid]


@pytest.mark.parametrize("skip_flag", ["--dry-run", "--no-worktree-cleanup"])
def test_cmd_retire_skips_cleanup_on_dry_run_and_no_worktree_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_flag: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "22222222-2222-4222-8222-222222222222"
    _seed_shift_card(shifts_dir, cid, "slot_skip", completed=True)

    pool_state = _install_fake_worktree_pool(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)

    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "retire",
            "--cid",
            cid,
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-jev",
            skip_flag,
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert pool_state["cleanup_calls"] == []
    if skip_flag == "--dry-run":
        assert hints_state["prune_calls"] == []
    else:
        assert hints_state["prune_calls"] == [[cid]]


def test_cmd_retire_fail_open_when_cleanup_and_hint_prune_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "33333333-3333-4333-8333-333333333333"
    _seed_shift_card(shifts_dir, cid, "slot_failopen", completed=True)

    _install_fake_worktree_pool(monkeypatch, cleanup_raises=RuntimeError("boom cleanup"))
    _install_fake_card_hints(monkeypatch, prune_raises=RuntimeError("boom prune"))

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "retire",
            "--cid",
            cid,
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-jev",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    out_obj = json.loads(captured.out)
    assert out_obj["ok"] is True
    organs = {c["organ"] for c in degraded_calls}
    assert "worktree_pool_cleanup" in organs
    assert "card_hints_prune" in organs


# ---------------------------------------------------------------------------
# 6. cmd_close_wave post-wave consolidation idempotency, gating, ImportError
# ---------------------------------------------------------------------------


def test_cmd_close_wave_runs_consolidation_once_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[argparse.Namespace] = []
    fake_cw = types.ModuleType("fractalpus.bus.close_wave")
    fake_cw.run_post_wave_consolidation = lambda a: calls.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.close_wave", fake_cw)

    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: 0)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=False, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == 0
    assert args._consolidation_ran is True
    assert len(calls) == 1

    # Second call with same args is idempotent
    assert retire_mod.cmd_close_wave(args) == 0
    assert len(calls) == 1


@pytest.mark.parametrize("dry_run,ret_code", [(True, 0), (False, 1)])
def test_cmd_close_wave_skips_consolidation_on_dry_run_or_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
    ret_code: int,
) -> None:
    calls: list[argparse.Namespace] = []
    fake_cw = types.ModuleType("fractalpus.bus.close_wave")
    fake_cw.run_post_wave_consolidation = lambda a: calls.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.close_wave", fake_cw)

    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: ret_code)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=dry_run, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == ret_code
    assert calls == []
    assert not getattr(args, "_consolidation_ran", False)


def test_cmd_close_wave_degrades_cleanly_on_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "fractalpus.bus.close_wave":
            raise ImportError("missing close_wave")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "fractalpus.bus.close_wave", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: 0)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=False, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == 0


# ---------------------------------------------------------------------------
# 7. EXPIRED ReservationStateError RSI fix in _run_post_retire_hooks
# ---------------------------------------------------------------------------


def test_retire_expired_reservation_settles_cleanly_without_degraded_noise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "44444444-4444-4444-8444-444444444444"
    _seed_shift_card(shifts_dir, cid, "slot_expired", completed=True)
    # Add budget_reservation_id to the seeded card
    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = "res-expired-001"
    card_path.write_text(json.dumps(card), encoding="utf-8")

    class ReservationStateError(Exception):
        pass

    class _FakeLedger:
        def reap_expired(self) -> int:
            return 0

        def close(self) -> None:
            pass

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: _FakeLedger())
    monkeypatch.setattr(
        org_bus,
        "budget_finalize_launch",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ReservationStateError("Cannot commit reservation 'res-expired-001' in state 'EXPIRED'")
        ),
    )

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    captured = capsys.readouterr()
    assert res["ok"] is True
    assert "res-expired-001" in res["budget_settled"]
    assert degraded_calls == []
    assert "[degraded-organ]" not in captured.err


def test_retire_non_expired_reservation_error_still_logs_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "55555555-5555-4555-8555-555555555555"
    _seed_shift_card(shifts_dir, cid, "slot_bad_res", completed=True)
    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = "res-broken-001"
    card_path.write_text(json.dumps(card), encoding="utf-8")

    class _FakeLedger:
        def reap_expired(self) -> int:
            return 0

        def close(self) -> None:
            pass

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: _FakeLedger())
    monkeypatch.setattr(
        org_bus,
        "budget_finalize_launch",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("sqlite disk I/O error")),
    )

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    assert res["ok"] is True
    assert "res-broken-001" not in res["budget_settled"]
    assert any(c["organ"] == "budget_finalize_launch" for c in degraded_calls)


def test_retire_real_budget_ledger_expired_reservation_skips_degraded_organ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.budget.ledger import BudgetLedger

    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "66666666-6666-4666-8666-666666666666"
    _seed_shift_card(shifts_dir, cid, "slot_real_expired", completed=True)

    ledger = BudgetLedger(ops / "budget.sqlite")
    ledger.set_cap("org_bus", 100.0)
    handle = ledger.reserve("agent-1", "org_bus", 1.0, lease_ttl_s=1.0, now=1.0)
    # Expire the reservation
    assert ledger.reap_expired(now=100.0) == 1

    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = handle.reservation_id
    card_path.write_text(json.dumps(card), encoding="utf-8")

    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: ledger)

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    captured = capsys.readouterr()
    assert res["ok"] is True
    assert handle.reservation_id in res["budget_settled"]
    assert "[degraded-organ]" not in captured.err
