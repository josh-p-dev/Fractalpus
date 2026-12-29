"""Unit tests for fail-closed empty untitled orphan reaping and autopilot detached spawn."""
from __future__ import annotations

import json
import pathlib
import subprocess
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor
from fractalpus.bus.tidy import reap_empty_untitled_orphans, tidy_bus_sidebar
from fractalpus.bus_cells.cs_transport_cell import ConversationServiceError
from fractalpus.subprocess_utils import WIN32_CREATE_NO_WINDOW

_NOW_TS = 1_800_000_000.0
_OLD_ISO = "2027-01-15T07:50:00Z"  # ~600s before _NOW_TS (1800000000 = 2027-01-15T08:00:00Z)
_FRESH_ISO = "2027-01-15T07:59:30Z"  # 30s before _NOW_TS


def _make_conv(
    cid: str,
    *,
    title: str = "",
    summary: str = "",
    pinned: bool = False,
    starred: bool = False,
    archived: bool = False,
    run_state: str = "RUN_STATE_IDLE",
    update_time: str | None = None,
    create_time: str | None = _OLD_ISO,
    project_id: str = "Fractalpus",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    ann: dict[str, Any] = {
        "title": title,
        "pinned": pinned,
        "starred": starred,
        "archived": archived,
    }
    if tags is not None:
        ann["tags"] = tags
    state: dict[str, Any] = {
        "summary": summary,
        "runState": run_state,
    }
    if update_time is not None:
        state["updateTime"] = update_time
    meta: dict[str, Any] = {"projectId": project_id}
    if create_time is not None:
        meta["createTime"] = create_time
    return {
        "conversationId": cid,
        "annotations": ann,
        "state": state,
        "metadata": meta,
    }


class _FakeOrgBus:
    def __init__(
        self,
        convs: list[dict[str, Any]],
        *,
        delete_error: Exception | None = None,
    ) -> None:
        self._convs = convs
        self._delete_error = delete_error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, dict(payload)))
        if method == "ListConversations":
            return {"conversations": list(self._convs)}
        if method == "DeleteConversation":
            if self._delete_error is not None:
                raise self._delete_error
            return {"ok": True}
        if method == "UpdateConversation":
            return {"ok": True}
        return {}


def _init_repo(tmp_path: pathlib.Path) -> str:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"project_id": tmp_path.name, "antigravity_project_id": tmp_path.name}),
        encoding="utf-8",
    )
    return tmp_path.name


def test_reap_strictly_empty_aged_orphan_is_deleted(tmp_path: pathlib.Path) -> None:
    proj = _init_repo(tmp_path)
    brain = tmp_path / "brain"
    cid = "orphan-empty-1"
    # Auto-created empty scratch/ and .user_uploaded/ directories MUST NOT block reaping.
    (brain / cid / "scratch").mkdir(parents=True)
    (brain / cid / ".user_uploaded").mkdir(parents=True)
    (brain / cid / ".system_generated" / "logs").mkdir(parents=True)
    (brain / cid / ".system_generated" / "logs" / "transcript.jsonl").write_text("", encoding="utf-8")

    bus = _FakeOrgBus([_make_conv(cid, project_id=proj, tags=["l2", "sniper"])])
    res = reap_empty_untitled_orphans(
        repo_root=str(tmp_path),
        project_id=proj,
        dry_run=False,
        min_age_seconds=120.0,
        current_conversation_id="self-cid",
        brain_dir=brain,
        now_ts=_NOW_TS,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert len(res["reaped"]) == 1
    assert res["reaped"][0]["conversation_id"] == cid
    assert res["reaped"][0]["action"] == "deleted"
    assert ("DeleteConversation", {"conversationId": cid}) in bus.calls


def test_reap_dry_run_reports_candidates_without_mutating(tmp_path: pathlib.Path) -> None:
    proj = _init_repo(tmp_path)
    cid = "orphan-dry-1"
    bus = _FakeOrgBus([_make_conv(cid, project_id=proj)])
    res = reap_empty_untitled_orphans(
        repo_root=str(tmp_path),
        project_id=proj,
        dry_run=True,
        min_age_seconds=120.0,
        current_conversation_id="self-cid",
        brain_dir=tmp_path / "brain",
        now_ts=_NOW_TS,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert len(res["candidates"]) == 1
    assert res["reaped"] == []
    assert all(m == "ListConversations" for m, _ in bus.calls)


@pytest.mark.parametrize("status_code", [404, 405, 501])
def test_reap_falls_back_to_archive_when_delete_unsupported(
    tmp_path: pathlib.Path, status_code: int
) -> None:
    proj = _init_repo(tmp_path)
    cid = f"orphan-fallback-{status_code}"
    bus = _FakeOrgBus(
        [_make_conv(cid, project_id=proj)],
        delete_error=ConversationServiceError(
            f"ConversationService/DeleteConversation HTTP {status_code}",
            status_code=status_code,
        ),
    )
    res = reap_empty_untitled_orphans(
        repo_root=str(tmp_path),
        project_id=proj,
        dry_run=False,
        min_age_seconds=120.0,
        current_conversation_id="self-cid",
        brain_dir=tmp_path / "brain",
        now_ts=_NOW_TS,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert len(res["reaped"]) == 1
    assert res["reaped"][0]["action"] == "archived_fallback"
    assert (
        "UpdateConversation",
        {"conversationId": cid, "annotations": {"pinned": False, "archived": True}},
    ) in bus.calls


def test_fail_closed_skips_all_protected_cases(tmp_path: pathlib.Path) -> None:
    proj = _init_repo(tmp_path)
    brain = tmp_path / "brain"

    # Case: transcript.jsonl has >= 1 line
    cid_transcript = "skip-transcript"
    (brain / cid_transcript / ".system_generated" / "logs").mkdir(parents=True)
    (brain / cid_transcript / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        '{"role":"user","text":"hello"}\n', encoding="utf-8"
    )

    # Case: user file inside scratch/
    cid_scratch_file = "skip-scratch-file"
    (brain / cid_scratch_file / "scratch").mkdir(parents=True)
    (brain / cid_scratch_file / "scratch" / "notes.txt").write_text("hi", encoding="utf-8")

    # Case: user file directly in brain/<cid>/
    cid_root_file = "skip-root-file"
    (brain / cid_root_file).mkdir(parents=True)
    (brain / cid_root_file / "plan.md").write_text("# plan", encoding="utf-8")

    convs = [
        _make_conv("skip-running", run_state="RUN_STATE_RUNNING", project_id=proj),
        _make_conv("skip-titled", title="My Chat", project_id=proj),
        _make_conv("skip-summary", summary="Did work", project_id=proj),
        _make_conv("skip-updated", update_time=_OLD_ISO, project_id=proj),
        _make_conv("skip-pinned", pinned=True, project_id=proj),
        _make_conv("skip-starred", starred=True, project_id=proj),
        _make_conv("self-cid", project_id=proj),
        _make_conv("skip-young", create_time=_FRESH_ISO, project_id=proj),
        _make_conv("skip-no-create", create_time=None, project_id=proj),
        _make_conv("skip-bad-create", create_time="not-a-timestamp", project_id=proj),
        _make_conv(cid_transcript, project_id=proj),
        _make_conv(cid_scratch_file, project_id=proj),
        _make_conv(cid_root_file, project_id=proj),
    ]
    bus = _FakeOrgBus(convs)
    res = reap_empty_untitled_orphans(
        repo_root=str(tmp_path),
        project_id=proj,
        dry_run=False,
        min_age_seconds=120.0,
        current_conversation_id="self-cid",
        brain_dir=brain,
        now_ts=_NOW_TS,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert res["candidates"] == []
    assert res["reaped"] == []
    skipped_by_cid = {item["conversation_id"]: item["reason"] for item in res["skipped"]}
    assert skipped_by_cid["skip-running"].startswith("run_state:")
    assert skipped_by_cid["skip-titled"] == "has_title_or_summary"
    assert skipped_by_cid["skip-summary"] == "has_title_or_summary"
    assert skipped_by_cid["skip-updated"] == "has_update_time"
    assert skipped_by_cid["skip-pinned"] == "pinned"
    assert skipped_by_cid["skip-starred"] == "starred"
    assert skipped_by_cid["self-cid"] == "self_conversation"
    assert skipped_by_cid["skip-young"] == "too_young"
    assert skipped_by_cid["skip-no-create"] == "missing_or_unparseable_create_time"
    assert skipped_by_cid["skip-bad-create"] == "missing_or_unparseable_create_time"
    assert skipped_by_cid[cid_transcript] == "transcript_non_empty"
    assert skipped_by_cid[cid_scratch_file] == "user_files_present"
    assert skipped_by_cid[cid_root_file] == "user_files_present"


def test_tidy_bus_sidebar_wires_untitled_reaper_and_opt_out(tmp_path: pathlib.Path) -> None:
    cid = "orphan-tidy-1"
    bus = _FakeOrgBus([_make_conv(cid, project_id=tmp_path.name)])

    res_default = tidy_bus_sidebar(
        repo_root=str(tmp_path),
        dry_run=True,
        org_bus_mod=bus,
    )
    assert res_default["reap_untitled"] is True
    assert "untitled_orphans_reaped" in res_default
    assert "untitled_orphans_skipped" in res_default

    res_opt_out = tidy_bus_sidebar(
        repo_root=str(tmp_path),
        dry_run=True,
        reap_untitled=False,
        org_bus_mod=bus,
    )
    assert res_opt_out["reap_untitled"] is False
    assert res_opt_out["untitled_orphans_reaped"] == []
    assert res_opt_out["untitled_orphans_candidates"] == []


def test_autopilot_orphan_reaper_throttles_untitled_sweep_and_is_non_fatal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    sup = daemon_supervisor.AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        clock=lambda: now[0],
    )
    monkeypatch.setattr(
        "fractalpus.bus.reap_orphans.sweep_orphans",
        lambda **kwargs: {"ok": True, "reaped": []},
    )
    sweep_calls: list[float] = []

    def _boom(**kwargs: Any) -> dict[str, Any]:
        sweep_calls.append(float(kwargs.get("now_ts") or 0.0))
        raise RuntimeError("CS env unavailable")

    monkeypatch.setattr("fractalpus.bus.tidy.reap_empty_untitled_orphans", _boom)

    first = sup._run_orphan_reaper(dry_run=False)
    assert first["ok"] is True
    assert first["untitled_orphan_sweep"]["ok"] is False
    assert len(sweep_calls) == 1

    # Within 5 minutes -> throttled (no second call)
    now[0] += 60.0
    second = sup._run_orphan_reaper(dry_run=False)
    assert "untitled_orphan_sweep" not in second
    assert len(sweep_calls) == 1

    # After >= 5 minutes -> runs again
    now[0] += 250.0
    third = sup._run_orphan_reaper(dry_run=False)
    assert "untitled_orphan_sweep" in third
    assert len(sweep_calls) == 2


def test_autopilot_spawn_background_daemon_detaches_pipes_on_windows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 42424
        _handle = None

        def poll(self) -> None:
            return None

    def _fake_popen(*args: Any, **kwargs: Any) -> _FakeProc:
        captured.append(dict(kwargs))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    _, receipt = daemon_supervisor._spawn_background_daemon(
        ["python", "-m", "fractalpus", "autopilot", "start", "--foreground"],
        cwd=tmp_path,
        stderr_fh=None,
        platform="win32",
    )

    assert len(captured) == 1
    kw = captured[0]
    assert kw["stdin"] is subprocess.DEVNULL
    assert kw["stdout"] is subprocess.DEVNULL
    assert kw["stderr"] is subprocess.DEVNULL
    assert kw["close_fds"] is True
    assert (kw["creationflags"] & WIN32_CREATE_NO_WINDOW) == WIN32_CREATE_NO_WINDOW
    assert (
        kw["creationflags"] & daemon_supervisor.WIN32_CREATE_NEW_PROCESS_GROUP
    ) == daemon_supervisor.WIN32_CREATE_NEW_PROCESS_GROUP
    assert receipt["creationflags"] == kw["creationflags"]
