"""Tests for Windows .cmd/.bat shim resolution and UTF-8 stdin piping in codex_astra.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.s2_providers import codex_astra as codex_astra_mod
from fractalpus.smartscripts.s2_providers.base import (
    MultimodalS2Request,
    S2ProviderError,
)
from fractalpus.smartscripts.s2_providers.codex_astra import (
    CodexAstraProvider,
    _wrap_windows_cmd_shim,
)


class _RecordingPopen:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: str = '{"ok": true}',
        stderr: str = "",
        raise_on_communicate: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.communicate_calls: list[dict[str, Any]] = []
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._raise_on_communicate = raise_on_communicate
        self.pid = 42424

    def __call__(self, cmd: list[str], **kwargs: Any) -> _RecordingPopen:
        self.calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        return self

    def communicate(
        self,
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        self.communicate_calls.append({"input": input, "timeout": timeout})
        if self._raise_on_communicate is not None:
            raise self._raise_on_communicate
        return self._stdout, self._stderr

    def kill(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode


@pytest.mark.parametrize("ext", [".cmd", ".CMD", ".bat", ".BAT"])
def test_wrap_windows_cmd_shim_wraps_batch_executables_on_win32(
    monkeypatch: pytest.MonkeyPatch, ext: str
) -> None:
    monkeypatch.setenv("COMSPEC", "cmd-shell.exe")
    bin_path = "C:" + "\\tools\\codex" + ext
    wrapped = _wrap_windows_cmd_shim([bin_path, "exec", "-"], platform="win32")
    assert wrapped == ["cmd-shell.exe", "/d", "/s", "/c", bin_path, "exec", "-"]


@pytest.mark.parametrize(
    ("platform", "binary"),
    [
        ("win32", "C:" + "\\tools\\codex.exe"),
        ("win32", "C:" + "\\tools\\codex"),
        ("linux", "/usr/local/bin/codex"),
        ("darwin", "/opt/bin/codex"),
        ("linux", "/usr/local/bin/codex.cmd"),
    ],
)
def test_wrap_windows_cmd_shim_does_not_wrap_direct_binaries_or_posix(
    platform: str, binary: str
) -> None:
    argv = [binary, "exec", "-"]
    assert _wrap_windows_cmd_shim(argv, platform=platform) == argv


def test_build_command_wraps_windows_cmd_shim_and_uses_stdin_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_path = "C:" + "\\npm\\codex.CMD"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", "cmd.exe")
    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: shim_path)

    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt="A" * 50_000 + " \u2603 \u00e9", repo_root=tmp_path)
    cmd = provider._build_command(
        model="gpt-test",
        prompt=req.prompt,
        request=req,
        out_path=tmp_path / "out.txt",
        cwd=tmp_path,
    )

    assert cmd[:4] == ["cmd.exe", "/d", "/s", "/c"]
    assert cmd[4] == shim_path
    assert cmd[-1] == "-"
    assert all(len(part) < 40_000 for part in cmd)


def test_build_command_portable_script_uses_prompt_stdin_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portable = tmp_path / "scripts" / "invoke_astra_portable.py"
    portable.parent.mkdir(parents=True)
    portable.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: None)

    large_prompt = "B" * 50_000 + " \u2713 \u4e2d\u6587"
    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt=large_prompt, repo_root=tmp_path)
    cmd = provider._build_command(
        model="gpt-test",
        prompt=large_prompt,
        request=req,
        out_path=tmp_path / "out.txt",
        cwd=tmp_path,
    )

    assert cmd[0] == sys.executable
    assert cmd[1] == str(portable)
    assert "--prompt-stdin" in cmd
    assert cmd[-1] == "--prompt-stdin"
    assert all(large_prompt not in part and len(part) < 40_000 for part in cmd)


def test_invoke_pipes_large_unicode_prompt_over_utf8_stdin_with_shell_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_path = "C:" + "\\npm\\codex.cmd"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", "cmd.exe")
    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: shim_path)

    recorder = _RecordingPopen(stdout='{"status": "ok"}')
    monkeypatch.setattr(codex_astra_mod.subprocess, "Popen", recorder)

    large_prompt = ("unicode-\u2603-\u00e9-" * 3_500).strip()
    assert len(large_prompt) > 40_000

    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt=large_prompt, repo_root=tmp_path, timeout_s=12.0)
    resp = provider.invoke(req)

    assert resp.status == "ok"
    assert resp.payload == {"status": "ok"}
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["kwargs"]["shell"] is False
    assert call["kwargs"]["stdin"] == subprocess.PIPE
    assert call["kwargs"]["text"] is True
    assert call["kwargs"]["encoding"] == "utf-8"
    assert call["kwargs"]["errors"] == "replace"
    assert call["cmd"][:5] == ["cmd.exe", "/d", "/s", "/c", shim_path]
    assert call["cmd"][-1] == "-"
    assert all(large_prompt not in part and len(part) < 40_000 for part in call["cmd"])

    assert len(recorder.communicate_calls) == 1
    assert recorder.communicate_calls[0]["input"] == large_prompt
    assert recorder.communicate_calls[0]["timeout"] == 12.0


def test_invoke_uses_devnull_stdin_when_prompt_is_empty_or_whitespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: "/usr/local/bin/codex")

    recorder = _RecordingPopen(stdout='{"empty": true}')
    monkeypatch.setattr(codex_astra_mod.subprocess, "Popen", recorder)

    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt="   \n\t  ", repo_root=tmp_path, timeout_s=5.0)
    provider.invoke(req)

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["kwargs"]["shell"] is False
    assert recorder.calls[0]["kwargs"]["stdin"] == subprocess.DEVNULL
    assert recorder.calls[0]["kwargs"]["encoding"] == "utf-8"
    assert recorder.communicate_calls == [{"input": None, "timeout": 5.0}]


def test_invoke_timeout_kills_process_tree_and_raises_s2_provider_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: "/usr/local/bin/codex")

    killed: list[Any] = []
    monkeypatch.setattr(codex_astra_mod, "kill_process_tree", killed.append)

    recorder = _RecordingPopen(
        raise_on_communicate=subprocess.TimeoutExpired(cmd=["codex"], timeout=1.5)
    )
    monkeypatch.setattr(codex_astra_mod.subprocess, "Popen", recorder)

    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt="ping", repo_root=tmp_path, timeout_s=1.5)
    with pytest.raises(S2ProviderError, match="timed out"):
        provider.invoke(req)

    assert len(killed) == 1
    assert killed[0] is recorder


def test_invoke_nonzero_exit_raises_s2_provider_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(codex_astra_mod.shutil, "which", lambda _name: "/usr/local/bin/codex")

    recorder = _RecordingPopen(returncode=2, stdout="", stderr="boom failure")
    monkeypatch.setattr(codex_astra_mod.subprocess, "Popen", recorder)

    provider = CodexAstraProvider(repo_root=tmp_path)
    req = MultimodalS2Request(prompt="ping", repo_root=tmp_path, timeout_s=5.0)
    with pytest.raises(S2ProviderError, match="exited with code 2"):
        provider.invoke(req)
