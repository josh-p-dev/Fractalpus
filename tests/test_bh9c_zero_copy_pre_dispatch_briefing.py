"""Tests for BH-9C (#9529) zero-copy per-launch PreDispatchSnapshot caching."""
from __future__ import annotations

import json
import pathlib
import types
from typing import Any

import pytest

from fractalpus.bus_cells import conversation_create_cell as ccc
from fractalpus.bus_cells import manifest_launch_cell as mlc

_SYNTHETIC_L0_MODEL = "synthetic-model-a"


def _write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_fake_ob(
    *,
    primary_root: pathlib.Path | None = None,
    cmd_calls: list[list[str]] | None = None,
    read_calls: list[pathlib.Path] | None = None,
    create_resp: dict[str, Any] | None = None,
) -> types.SimpleNamespace:
    def _run_cmd_capture(cmd: list[str], **_kwargs: Any) -> tuple[int, str, str]:
        if cmd_calls is not None:
            cmd_calls.append(list(cmd))
        if primary_root is not None:
            return 0, str(primary_root / ".git"), ""
        return 1, "", "not a git repo"

    def _norm_dedup_path_key(p: pathlib.Path | str) -> str:
        return str(pathlib.Path(p).resolve()).lower()

    def _read_json_dict_quiet(p: pathlib.Path) -> dict[str, Any]:
        if read_calls is not None:
            read_calls.append(p)
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _validate_child_model(_model: str, **_kwargs: Any) -> None:
        return None

    def _call_cs(_method: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return create_resp or {
            "conversation": {"id": "11111111-1111-1111-1111-111111111111", "model": _SYNTHETIC_L0_MODEL}
        }

    def _verify_returned_model(
        conv: dict[str, Any],
        requested: str,
        *,
        allow_l0: bool = False,
        level: str = "",
        cwd: pathlib.Path | None = None,
        snapshot: ccc.PreDispatchSnapshot | None = None,
    ) -> None:
        ccc._verify_returned_model(
            conv,
            requested,
            allow_l0=allow_l0,
            level=level,
            cwd=cwd,
            snapshot=snapshot,
        )

    def _apply_conversation_pin(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    return types.SimpleNamespace(
        _run_cmd_capture=_run_cmd_capture,
        _norm_dedup_path_key=_norm_dedup_path_key,
        _read_json_dict_quiet=_read_json_dict_quiet,
        validate_child_model=_validate_child_model,
        call_cs=_call_cs,
        _verify_returned_model=_verify_returned_model,
        _apply_conversation_pin=_apply_conversation_pin,
    )


def test_per_batch_mission_and_prompt_memoization_and_parity(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "MISSION.json",
        {
            "status": "active",
            "superseded_by": None,
            "goal_mode": True,
            "revision": 7,
            "project": "demo",
            "stop_condition": "Ship BH-9C cleanly.",
        },
    )

    cfg_calls = 0
    orig_load_config = ccc.config_loader.load_config

    def _counting_load_config(cwd: pathlib.Path | str | None = None) -> dict[str, Any]:
        nonlocal cfg_calls
        cfg_calls += 1
        return {"models": {"l0": _SYNTHETIC_L0_MODEL}}

    read_calls = 0
    orig_read_text = pathlib.Path.read_text

    def _counting_read_text(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self.name == "MISSION.json":
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(ccc.config_loader, "load_config", _counting_load_config)
    monkeypatch.setattr(pathlib.Path, "read_text", _counting_read_text)
    assert orig_load_config is not None

    # Uncached baseline (snapshot=None)
    prompt_no_snap, meta_no_snap = ccc.apply_l0_goal_prompt(
        "Continue shift work.",
        level="L0",
        cwd=tmp_path,
        ops_dir=ops_dir,
    )
    assert read_calls == 1
    assert cfg_calls == 1

    # Shared snapshot across 5 children -> 1 MISSION.json read, 1 config read
    read_calls = 0
    cfg_calls = 0
    snap = ccc.PreDispatchSnapshot()
    for _ in range(5):
        contract = ccc.load_active_l0_goal_contract(tmp_path, ops_dir=ops_dir, snapshot=snap)
        prompt_snap, meta_snap = ccc.apply_l0_goal_prompt(
            "Continue shift work.",
            level="L0",
            cwd=tmp_path,
            ops_dir=ops_dir,
            snapshot=snap,
        )
        assert contract is not None
        assert prompt_snap == prompt_no_snap
        assert meta_snap == meta_no_snap

    assert read_calls == 1
    assert cfg_calls == 1
    assert snap.stats["hits"] >= 9
    assert snap.stats["misses"] == 2


def test_single_create_full_conversation_deduplicates_config_reads(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "MISSION.json",
        {
            "status": "active",
            "superseded_by": None,
            "goal_mode": True,
            "stop_condition": "Verify single-call dedup.",
        },
    )

    cfg_calls = 0

    def _counting_load_config(_cwd: pathlib.Path | str | None = None) -> dict[str, Any]:
        nonlocal cfg_calls
        cfg_calls += 1
        return {
            "models": {"l0": _SYNTHETIC_L0_MODEL, "allowed_l0_models": [_SYNTHETIC_L0_MODEL]},
            "topology": {"auto_pin_levels": ["L0"]},
        }

    fake_ob = _make_fake_ob(
        create_resp={"conversation": {"id": "22222222-2222-2222-2222-222222222222", "model": _SYNTHETIC_L0_MODEL}},
    )
    monkeypatch.setattr(ccc, "get_org_bus", lambda: fake_ob)
    monkeypatch.setattr(ccc.config_loader, "load_config", _counting_load_config)

    conv, wire_model = ccc.create_full_conversation(
        project_id="proj-1",
        title="[L0] Test Shift",
        model=_SYNTHETIC_L0_MODEL,
        tags=["level:l0"],
        prompt_text="Run shift.",
        allow_l0=True,
        cwd=tmp_path,
        level="L0",
    )
    assert conv["id"] == "22222222-2222-2222-2222-222222222222"
    assert wire_model == _SYNTHETIC_L0_MODEL
    # Even with default snapshot=None, cfg is loaded once and reused internally.
    assert cfg_calls == 1


def test_manifest_helpers_memoization_and_parity(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_root = tmp_path / "primary"
    wt_root = tmp_path / "wt"
    shifts_dir = primary_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    wt_root.mkdir(parents=True)
    (primary_root / ".git").mkdir(parents=True)

    active_cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    retired_cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    _write_json(shifts_dir / f"{active_cid}.json", {"conversation_id": active_cid, "active": True})
    _write_json(shifts_dir / f"{retired_cid}.json", {"conversation_id": retired_cid, "retired": True})

    cmd_calls: list[list[str]] = []
    read_calls: list[pathlib.Path] = []
    fake_ob = _make_fake_ob(primary_root=primary_root, cmd_calls=cmd_calls, read_calls=read_calls)
    monkeypatch.setattr(mlc, "get_org_bus", lambda: fake_ob)

    cfg_calls = 0
    paths_calls = 0

    def _counting_load_config(_cwd: pathlib.Path | str | None = None) -> dict[str, Any]:
        nonlocal cfg_calls
        cfg_calls += 1
        return {}

    def _counting_resolve_paths(_root: pathlib.Path | str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal paths_calls
        paths_calls += 1
        return {"shifts_dir": str(shifts_dir)}

    monkeypatch.setattr(mlc.config_loader, "load_config", _counting_load_config)
    monkeypatch.setattr(mlc.config_loader, "resolve_paths", _counting_resolve_paths)

    cap_calls = 0

    def _counting_cap_index(_root: pathlib.Path, *, task_context: str = "") -> dict[str, Any]:
        nonlocal cap_calls
        cap_calls += 1
        return {"decision_hints": [f"hint-for:{task_context}"]}

    import fractalpus.capability_discovery as cap_mod

    monkeypatch.setattr(cap_mod, "build_action_time_capability_index", _counting_cap_index)

    # Parity baseline without snapshot
    expected_root = mlc._resolve_primary_repo_root(wt_root)
    expected_cids = mlc._collect_live_parent_cids(shifts_dir)
    expected_hints = mlc._format_capability_hints_header(wt_root, task_context="sync")

    cmd_calls.clear()
    read_calls.clear()
    cfg_calls = 0
    paths_calls = 0
    cap_calls = 0

    snap = ccc.PreDispatchSnapshot()
    for i in range(4):
        assert mlc._resolve_primary_repo_root(wt_root, snapshot=snap) == expected_root
        cids = mlc._collect_live_parent_cids(shifts_dir, snapshot=snap)
        assert cids == expected_cids
        # Mutating returned copy must not corrupt cached snapshot state.
        cids.add("cccccccc-cccc-cccc-cccc-cccccccccccc")
        written = mlc._index_shift_card_to_central_dir(
            {"conversation_id": f"dddddddd-dddd-dddd-dddd-00000000000{i}"},
            [],
            ws_root=wt_root,
            snapshot=snap,
        )
        assert len(written) == 1
        assert mlc._format_capability_hints_header(wt_root, task_context="sync", snapshot=snap) == expected_hints

    assert len(cmd_calls) == 1
    assert len(read_calls) == 2  # active + retired shift card read once
    assert cfg_calls == 1
    assert paths_calls == 1
    assert cap_calls == 1
    assert mlc._collect_live_parent_cids(shifts_dir, snapshot=snap) == expected_cids


def test_fresh_reads_across_separate_snapshots(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    mission_path = ops_dir / "MISSION.json"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    _write_json(
        mission_path,
        {
            "status": "active",
            "superseded_by": None,
            "goal_mode": True,
            "stop_condition": "Phase 1.",
        },
    )
    cid1 = "11111111-1111-1111-1111-111111111111"
    cid2 = "22222222-2222-2222-2222-222222222222"
    _write_json(shifts_dir / f"{cid1}.json", {"conversation_id": cid1, "active": True})

    fake_ob = _make_fake_ob()
    monkeypatch.setattr(mlc, "get_org_bus", lambda: fake_ob)

    snap1 = ccc.PreDispatchSnapshot()
    c1 = ccc.load_active_l0_goal_contract(tmp_path, ops_dir=ops_dir, snapshot=snap1)
    assert c1 is not None and c1["stop_condition"] == "Phase 1."
    assert mlc._collect_live_parent_cids(shifts_dir, snapshot=snap1) == {cid1}

    # Modify disk state between distinct launch batches.
    _write_json(
        mission_path,
        {
            "status": "active",
            "superseded_by": None,
            "goal_mode": True,
            "stop_condition": "Phase 2.",
        },
    )
    _write_json(shifts_dir / f"{cid2}.json", {"conversation_id": cid2, "active": True})

    # New snapshot immediately observes fresh disk state.
    snap2 = ccc.PreDispatchSnapshot()
    c2 = ccc.load_active_l0_goal_contract(tmp_path, ops_dir=ops_dir, snapshot=snap2)
    assert c2 is not None and c2["stop_condition"] == "Phase 2."
    assert mlc._collect_live_parent_cids(shifts_dir, snapshot=snap2) == {cid1, cid2}
