"""Concurrent preflight and 7-tuple/6-tuple gh_key regression tests (#8366, #8363)."""
from __future__ import annotations

import argparse
import json
import pathlib
import threading
from typing import Any

import pytest

from fractalpus import org_bus as real_org_bus
from fractalpus.bus.launch_cells import batch_preflight, batch_reserve, batch_runner


def _write_manifest(
    tmp_path: pathlib.Path,
    *,
    name: str,
    repo_root: pathlib.Path,
    project_id: str = "proj-cp2-8366",
    slots: list[dict[str, Any]],
    hotfix: bool = False,
) -> pathlib.Path:
    """Write a minimal valid manifest JSON and brief files under ``tmp_path``."""
    brief_dir = tmp_path / "briefs"
    brief_dir.mkdir(parents=True, exist_ok=True)
    convs: list[dict[str, Any]] = []
    for spec in slots:
        slot_name = str(spec["slot"])
        brief_path = brief_dir / f"{slot_name}.md"
        brief_path.write_text(f"# Brief for {slot_name}\n", encoding="utf-8")
        out_dir = tmp_path / "out" / name / slot_name
        conv: dict[str, Any] = {
            "slot": slot_name,
            "title": str(spec.get("title") or f"Task {slot_name}"),
            "level": str(spec.get("level") or "L3"),
            "role": str(spec.get("role") or "builder"),
            "brief_path": str(brief_path),
            "output_dir": str(out_dir),
            "owned_globs": list(spec["owned_globs"]),
            "ticket_issue": str(spec.get("ticket_issue") or "8366"),
            "epic_issue": str(spec.get("epic_issue") or "8363"),
            "status": "pending",
        }
        if spec.get("hotfix"):
            conv["hotfix"] = True
        convs.append(conv)

    payload: dict[str, Any] = {
        "schema_version": 1,
        "project_id": project_id,
        "repo_root": str(repo_root),
        "wave_id": f"wave-{name}",
        "epic_issue": "8363",
        "conversations": convs,
    }
    if hotfix:
        payload["hotfix"] = True

    manifest_path = tmp_path / f"{name}.json"
    manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return manifest_path


def _make_args(
    manifest_path: pathlib.Path,
    repo_root: pathlib.Path,
    *,
    project_id: str = "proj-cp2-8366",
    allow_glob_overlap: bool = False,
    hotfix: bool = False,
) -> argparse.Namespace:
    """Build a minimal ``argparse.Namespace`` matching ``cmd_launch`` expectations."""
    return argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo_root),
        project_id=project_id,
        slot="",
        shifts_dir=str(repo_root / ".ops" / "shifts"),
        allow_glob_overlap=allow_glob_overlap,
        force_relaunch=False,
        strict_topology=False,
        no_gh_issue=True,
        allow_peer_takeover=False,
        hotfix=hotfix,
        parent_cid="",
        allow_unverified_parent=True,
        disable_worktree_pool=True,
        ignore_disk_guard=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        wave_id="",
        plan_contract=None,
        red_handoff=False,
        no_central_index=True,
    )


class _OrgBusBoundary:
    """Delegate real org_bus logic while stubbing only external GH/RSI/schema boundaries."""

    def __getattr__(self, name: str) -> Any:
        return getattr(real_org_bus, name)

    def _enforce_gh_issue_binding(self, *_a: Any, **_kw: Any) -> None:
        return None

    def _enforce_peer_swarm_fairness(self, *_a: Any, **_kw: Any) -> None:
        return None

    def _format_capability_hints_header(self, *_a: Any, **_kw: Any) -> str:
        return ""

    def _enrich_brief_with_rsi(self, **kw: Any) -> str:
        return str(kw["brief_text"])

    def _validate_launch_manifest_schema(self, _manifest: dict[str, Any]) -> None:
        return None


def _patch_external_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    *,
    captured_gh_keys: list[tuple[Any, ...]] | None = None,
) -> _OrgBusBoundary:
    """Stub only post-reserve RPC/finalization boundaries while keeping preflight & reserve real."""
    ob = _OrgBusBoundary()
    monkeypatch.setattr(
        batch_runner,
        "run_post_reserve_planning",
        lambda *_a, **kw: (kw["prepared_lanes"], None, [], {}, [], "exec-test"),
    )
    monkeypatch.setattr(
        batch_runner,
        "execute_batch_rpcs",
        lambda prepared_lanes, **_kw: ([(ln, {"id": f"cid-{ln['entry']['slot']}"}, "mock-model") for ln in prepared_lanes], []),
    )
    monkeypatch.setattr(
        batch_runner,
        "finalize_batch_launched_lanes",
        lambda succeeded, *_a, **_kw: (len(succeeded), []),
    )
    monkeypatch.setattr(
        batch_runner,
        "emit_batch_summary_and_raise",
        lambda *_a, **_kw: 0,
    )

    if captured_gh_keys is not None:
        orig_prepare = batch_preflight.prepare_manifest_lanes_outside_lock

        def _recording_prepare(*args: Any, **kwargs: Any) -> int | None:
            rc = orig_prepare(*args, **kwargs)
            vp = kwargs["verified_preflight"]
            for entry in vp.values():
                gh_key = entry.get("gh_key")
                if isinstance(gh_key, tuple):
                    captured_gh_keys.append(gh_key)
            return rc

        monkeypatch.setattr(batch_runner, "prepare_manifest_lanes_outside_lock", _recording_prepare)
    return ob


@pytest.mark.parametrize("is_hotfix", [False, True])
def test_cmd_launch_single_manifest_7tuple_to_6tuple_succeeds_attempt_zero(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    is_hotfix: bool,
) -> None:
    """Real 7-tuple gh_key from preflight reconciles cleanly with 6-tuple live_gh_key on attempt 0."""
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True, exist_ok=True)
    captured_gh_keys: list[tuple[Any, ...]] = []
    ob = _patch_external_boundaries(monkeypatch, captured_gh_keys=captured_gh_keys)

    prepare_calls = 0
    reserve_calls = 0
    orig_prepare = batch_runner.prepare_manifest_lanes_outside_lock
    orig_reserve = batch_reserve.reserve_manifest_lanes_locked

    def _counting_prepare(*args: Any, **kwargs: Any) -> int | None:
        nonlocal prepare_calls
        prepare_calls += 1
        return orig_prepare(*args, **kwargs)

    def _counting_reserve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal reserve_calls
        reserve_calls += 1
        return orig_reserve(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "prepare_manifest_lanes_outside_lock", _counting_prepare)
    monkeypatch.setattr(batch_runner, "reserve_manifest_lanes_locked", _counting_reserve)

    manifest_path = _write_manifest(
        tmp_path,
        name=f"single_{int(is_hotfix)}",
        repo_root=repo_root,
        hotfix=is_hotfix,
        slots=[{"slot": "worker-a", "owned_globs": ["fractalpus/bus/alpha.py"], "hotfix": is_hotfix}],
    )
    args = _make_args(manifest_path, repo_root, hotfix=is_hotfix)

    rc = batch_runner.cmd_launch(args, org_bus_mod=ob)

    assert rc == 0
    assert prepare_calls == 1
    assert reserve_calls == 1
    assert captured_gh_keys
    _lvl, _epic, _ticket, _parent, _no_gh, _takeover, snap_is_hotfix = captured_gh_keys[0]
    assert snap_is_hotfix is is_hotfix
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["conversations"][0]["status"] == "reserving"


def test_cmd_launch_concurrent_disjoint_manifests_both_succeed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two distinct manifests with disjoint owned_globs and slots pass preflight simultaneously."""
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True, exist_ok=True)
    ob = _patch_external_boundaries(monkeypatch)

    barrier = threading.Barrier(2)
    orig_prepare = batch_preflight.prepare_manifest_lanes_outside_lock

    def _barrier_prepare(*args: Any, **kwargs: Any) -> int | None:
        barrier.wait(timeout=5.0)
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "prepare_manifest_lanes_outside_lock", _barrier_prepare)

    manifest_a = _write_manifest(
        tmp_path,
        name="disjoint_a",
        repo_root=repo_root,
        slots=[{"slot": "worker-alpha", "owned_globs": ["fractalpus/bus/alpha.py"]}],
    )
    manifest_b = _write_manifest(
        tmp_path,
        name="disjoint_b",
        repo_root=repo_root,
        slots=[{"slot": "worker-beta", "owned_globs": ["fractalpus/bus/beta.py"]}],
    )

    results: dict[str, int] = {}
    errors: dict[str, BaseException] = {}

    def _run(key: str, mpath: pathlib.Path) -> None:
        try:
            results[key] = batch_runner.cmd_launch(_make_args(mpath, repo_root), org_bus_mod=ob)
        except BaseException as exc:  # noqa: BLE001
            errors[key] = exc

    t_a = threading.Thread(target=_run, args=("a", manifest_a))
    t_b = threading.Thread(target=_run, args=("b", manifest_b))
    t_a.start()
    t_b.start()
    t_a.join(timeout=10.0)
    t_b.join(timeout=10.0)

    assert not t_a.is_alive()
    assert not t_b.is_alive()
    assert errors == {}
    assert results == {"a": 0, "b": 0}


@pytest.mark.parametrize(
    ("case_name", "slot_a", "globs_a", "slot_b", "globs_b", "expected_token"),
    [
        (
            "wildcard_overlap",
            "worker-a",
            ["fractalpus/bus/foo.py"],
            "worker-b",
            ["fractalpus/bus/*.py"],
            "fractalpus/bus/*.py",
        ),
        (
            "identical_glob",
            "worker-a",
            ["fractalpus/bus/shared.py"],
            "worker-b",
            ["fractalpus/bus/shared.py"],
            "fractalpus/bus/shared.py",
        ),
        (
            "slot_collision",
            "worker-same",
            ["fractalpus/bus/alpha.py"],
            "worker-same",
            ["fractalpus/bus/beta.py"],
            "worker-same",
        ),
    ],
)
def test_cmd_launch_concurrent_overlapping_manifests_fail_closed_and_cleanup(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    slot_a: str,
    globs_a: list[str],
    slot_b: str,
    globs_b: list[str],
    expected_token: str,
) -> None:
    """Overlapping active preflight fails closed with BusUserError and releases claims in finally."""
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True, exist_ok=True)
    ob = _patch_external_boundaries(monkeypatch)

    entered_preflight = threading.Event()
    release_preflight = threading.Event()
    orig_prepare = batch_preflight.prepare_manifest_lanes_outside_lock

    def _gated_prepare(*args: Any, **kwargs: Any) -> int | None:
        if not entered_preflight.is_set():
            entered_preflight.set()
            release_preflight.wait(timeout=5.0)
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "prepare_manifest_lanes_outside_lock", _gated_prepare)

    manifest_a = _write_manifest(
        tmp_path,
        name=f"{case_name}_a",
        repo_root=repo_root,
        slots=[{"slot": slot_a, "owned_globs": globs_a}],
    )
    manifest_b = _write_manifest(
        tmp_path,
        name=f"{case_name}_b",
        repo_root=repo_root,
        slots=[{"slot": slot_b, "owned_globs": globs_b}],
    )

    result_a: list[int] = []
    error_a: list[BaseException] = []

    def _run_a() -> None:
        try:
            result_a.append(batch_runner.cmd_launch(_make_args(manifest_a, repo_root), org_bus_mod=ob))
        except BaseException as exc:  # noqa: BLE001
            error_a.append(exc)

    thread_a = threading.Thread(target=_run_a)
    thread_a.start()
    try:
        assert entered_preflight.wait(timeout=5.0)
        with pytest.raises(real_org_bus.BusUserError) as exc_info:
            batch_runner.cmd_launch(
                _make_args(manifest_b, repo_root, allow_glob_overlap=False),
                org_bus_mod=ob,
            )
    finally:
        release_preflight.set()
        thread_a.join(timeout=10.0)

    assert not thread_a.is_alive()
    assert error_a == []
    assert result_a == [0]

    msg = str(exc_info.value)
    assert str(manifest_a) in msg
    assert expected_token in msg

    # Active-preflight claims must be released in finally so a subsequent launch succeeds.
    assert batch_runner.cmd_launch(_make_args(manifest_b, repo_root), org_bus_mod=ob) == 0


def test_cmd_launch_genuine_same_manifest_mutation_raises_runtime_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutating the same manifest on disk before every locked reload exhausts retries and raises."""
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True, exist_ok=True)
    ob = _patch_external_boundaries(monkeypatch)

    manifest_path = _write_manifest(
        tmp_path,
        name="mutating_same",
        repo_root=repo_root,
        slots=[{"slot": "worker-mut", "owned_globs": ["fractalpus/bus/initial.py"]}],
    )
    attempts = 0
    orig_prepare = batch_preflight.prepare_manifest_lanes_outside_lock

    def _mutating_prepare(*args: Any, **kwargs: Any) -> int | None:
        nonlocal attempts
        rc = orig_prepare(*args, **kwargs)
        attempts += 1
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["conversations"][0]["owned_globs"] = [f"fractalpus/bus/mutated_{attempts}.py"]
        manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return rc

    monkeypatch.setattr(batch_runner, "prepare_manifest_lanes_outside_lock", _mutating_prepare)

    with pytest.raises(RuntimeError, match="changed concurrently during launch preflight"):
        batch_runner.cmd_launch(_make_args(manifest_path, repo_root), org_bus_mod=ob)

    assert attempts == 3
