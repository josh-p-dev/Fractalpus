"""E2E tests for bundled SmartScripts discovery, feedback --output, and detached launcher."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.feedback_cmd import _dispatch_feedback
from fractalpus.commands.smartscripts_cmd import (
    _dispatch_smartscripts_cli,
    discover_bundled_smartscript_packs,
    find_bundled_smartscript_pack,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest
from fractalpus.subprocess_utils import (
    WIN32_BELOW_NORMAL_PRIORITY_CLASS,
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    spawn_detached_subprocess,
    windows_detached_subprocess_kwargs,
)


def test_find_bundled_smartscript_pack_downstream_feedback() -> None:
    found = find_bundled_smartscript_pack("downstream-feedback")
    assert found is not None
    pack_path, pack_data = found
    assert pack_path.is_file()
    assert pack_path.name == "downstream-feedback.smartscript.json"
    assert isinstance(pack_data, dict)
    assert pack_data.get("id") == "downstream-feedback" or pack_data.get("skill_id") == "downstream-feedback"


def test_discover_bundled_smartscript_packs_includes_downstream_feedback() -> None:
    packs = discover_bundled_smartscript_packs()
    assert len(packs) > 1
    assert "downstream-feedback" in packs
    assert packs["downstream-feedback"].is_file()


def test_inspect_bundled_pack_json_from_downstream_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    empty_store = tmp_path / "empty_store"
    rc = _dispatch_smartscripts_cli(
        ["inspect", "downstream-feedback", "--store-dir", str(empty_store), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "fractalpus.ss.v1"
    assert payload["verb"] == "inspect"
    assert payload["ok"] is True
    assert payload["source"] == "bundled_pack"
    assert payload["skill_id"] == "downstream-feedback"
    assert Path(payload["pack_path"]).is_file()


def test_inspect_bundled_pack_text_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    empty_store = tmp_path / "empty_store"
    rc = _dispatch_smartscripts_cli(
        ["inspect", "downstream-feedback", "--store-dir", str(empty_store)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "downstream-feedback" in out
    assert "bundled_pack" in out


def test_inspect_store_dir_takes_precedence_over_bundled_pack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    store_dir = tmp_path / "custom_store"
    skill_dir = store_dir / "downstream-feedback"
    skill_dir.mkdir(parents=True, exist_ok=True)
    script_source = "# custom store script\n"
    script_path = skill_dir / "v1.py"
    script_path.write_text(script_source, encoding="utf-8", newline="\n")
    script_sha = hashlib.sha256(script_source.encode("utf-8")).hexdigest()
    manifest = SmartScriptManifest(
        skill_id="downstream-feedback",
        workflow_name="downstream-feedback",
        version=1,
        script_filename="v1.py",
        script_sha256=script_sha,
    )
    (skill_dir / "v1.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": 1}) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    rc = _dispatch_smartscripts_cli(
        ["inspect", "downstream-feedback", "--store-dir", str(store_dir), "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload.get("source") != "bundled_pack"
    assert Path(payload["manifest_path"]).resolve() == (skill_dir / "v1.manifest.json").resolve()
    assert rc in {0, 1}


def test_inspect_unknown_skill_returns_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    empty_store = tmp_path / "empty_store"
    rc = _dispatch_smartscripts_cli(
        ["inspect", "nonexistent-skill-xyz-9999", "--store-dir", str(empty_store), "--json"]
    )
    assert rc != 0


def test_feedback_draft_output_single_file_bomless_lf(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_file = tmp_path / "nested" / "dir" / "report.md"
    rc = _dispatch_feedback(
        ["draft", "--repo-root", str(tmp_path), "--output", str(out_file), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert out_file.is_file()
    raw = out_file.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    raw.decode("utf-8")


def test_feedback_draft_output_existing_dir_returns_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    existing_dir = tmp_path / "already_a_dir"
    existing_dir.mkdir()
    rc = _dispatch_feedback(
        ["draft", "--repo-root", str(tmp_path), "--output", str(existing_dir), "--json"]
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"


def test_windows_detached_constants() -> None:
    assert WIN32_CREATE_NEW_PROCESS_GROUP == 0x00000200
    assert WIN32_CREATE_BREAKAWAY_FROM_JOB == 0x01000000


def test_windows_detached_kwargs_win32_defaults_and_strip() -> None:
    kwargs = windows_detached_subprocess_kwargs(
        WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE,
        platform="win32",
        below_normal=True,
        breakaway_from_job=True,
    )
    flags = kwargs["creationflags"]
    expected = (
        WIN32_CREATE_NO_WINDOW
        | WIN32_CREATE_NEW_PROCESS_GROUP
        | WIN32_CREATE_BREAKAWAY_FROM_JOB
        | WIN32_BELOW_NORMAL_PRIORITY_CLASS
    )
    assert (flags & expected) == expected
    assert (flags & WIN32_DETACHED_PROCESS) == 0
    assert (flags & WIN32_CREATE_NEW_CONSOLE) == 0
    if hasattr(subprocess, "STARTUPINFO"):
        si = kwargs["startupinfo"]
        assert si.dwFlags & int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        assert si.wShowWindow == int(getattr(subprocess, "SW_HIDE", 0))


def test_windows_detached_kwargs_win32_opt_out() -> None:
    kwargs = windows_detached_subprocess_kwargs(
        platform="win32",
        below_normal=False,
        breakaway_from_job=False,
    )
    flags = kwargs["creationflags"]
    assert (flags & WIN32_CREATE_NO_WINDOW) != 0
    assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
    assert (flags & WIN32_BELOW_NORMAL_PRIORITY_CLASS) == 0
    assert (flags & WIN32_CREATE_BREAKAWAY_FROM_JOB) == 0


def test_windows_detached_kwargs_linux() -> None:
    assert windows_detached_subprocess_kwargs(platform="linux") == {}
    assert windows_detached_subprocess_kwargs(0x42, platform="linux") == {"creationflags": 0x42}


def test_spawn_detached_subprocess_runs_real_child() -> None:
    proc = spawn_detached_subprocess(
        [sys.executable, "-c", "print('ok')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        below_normal=False,
    )
    stdout, _stderr = proc.communicate(timeout=45)
    assert proc.returncode == 0
    assert stdout.strip() == "ok"


def test_spawn_detached_subprocess_breakaway_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    sentinel = object()

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        if len(calls) == 1:
            raise PermissionError("breakaway denied")
        return sentinel

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    result = spawn_detached_subprocess(
        ["python", "-c", "pass"],
        platform="win32",
        breakaway_from_job=True,
    )
    assert result is sentinel
    assert len(calls) == 2
    assert (calls[0]["kwargs"]["creationflags"] & WIN32_CREATE_BREAKAWAY_FROM_JOB) != 0
    assert (calls[1]["kwargs"]["creationflags"] & WIN32_CREATE_BREAKAWAY_FROM_JOB) == 0


def test_spawn_detached_subprocess_empty_args_raises() -> None:
    with pytest.raises(ValueError):
        spawn_detached_subprocess([])
