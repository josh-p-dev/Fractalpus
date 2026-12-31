"""Behavioral tests for MCP fractalpus_smartscript_run params -> inputs parity (#5845)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.mcp_server.tools import MCPToolError, _tool_fractalpus_smartscript_run


class _RecordingRuntime:
    """Minimal stub runtime that mirrors SmartScriptRuntime.run(skill_id, inputs=...)."""

    def __init__(self, *, store_dir: Path, error: Exception | None = None) -> None:
        self.store_dir = store_dir
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run(self, skill_id: str, inputs: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.calls.append((skill_id, inputs))
        return {
            "skill_id": skill_id,
            "inputs": inputs,
            "status": "ok",
            "kwargs": kwargs,
        }


def test_smartscript_run_execute_passes_inputs_not_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[_RecordingRuntime] = []

    def _factory(*, store_dir: Path) -> _RecordingRuntime:
        rt = _RecordingRuntime(store_dir=store_dir)
        recorded.append(rt)
        return rt

    monkeypatch.setattr("fractalpus.smartscripts.runtime.SmartScriptRuntime", _factory)
    monkeypatch.setattr(
        "fractalpus.smartscripts.runtime.get_skill_status",
        lambda *, skill_id, store_dir: {"skill_id": skill_id, "exists": True},
    )

    result = _tool_fractalpus_smartscript_run(
        {
            "skill_id": "pulse",
            "mode": "execute",
            "store_dir": ".ops/smartscripts",
            "params": {"verbose": True, "count": 2},
        },
        tmp_path,
    )

    assert result["mode"] == "execute"
    assert result["skill_id"] == "pulse"
    assert result["receipt"]["inputs"] == {"verbose": True, "count": 2}
    assert len(recorded) == 1
    assert recorded[0].calls == [("pulse", {"verbose": True, "count": 2})]


@pytest.mark.parametrize("raw_params", [None, {}])
def test_smartscript_run_execute_accepts_none_and_empty_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_params: dict[str, Any] | None
) -> None:
    recorded: list[_RecordingRuntime] = []

    def _factory(*, store_dir: Path) -> _RecordingRuntime:
        rt = _RecordingRuntime(store_dir=store_dir)
        recorded.append(rt)
        return rt

    monkeypatch.setattr("fractalpus.smartscripts.runtime.SmartScriptRuntime", _factory)
    monkeypatch.setattr(
        "fractalpus.smartscripts.runtime.get_skill_status",
        lambda *, skill_id, store_dir: {"skill_id": skill_id, "exists": True},
    )

    args: dict[str, Any] = {
        "skill_id": "pulse",
        "mode": "execute",
        "store_dir": ".ops/smartscripts",
    }
    if raw_params is not None:
        args["params"] = raw_params

    result = _tool_fractalpus_smartscript_run(args, tmp_path)

    assert result["mode"] == "execute"
    assert result["receipt"]["inputs"] == {}
    assert recorded[0].calls == [("pulse", {})]


@pytest.mark.parametrize("bad_params", ["not-a-dict", [], 0, False, 123])
def test_smartscript_run_execute_rejects_non_dict_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_params: Any
) -> None:
    monkeypatch.setattr(
        "fractalpus.smartscripts.runtime.get_skill_status",
        lambda *, skill_id, store_dir: {"skill_id": skill_id, "exists": True},
    )

    with pytest.raises(MCPToolError, match="JSON object"):
        _tool_fractalpus_smartscript_run(
            {
                "skill_id": "pulse",
                "mode": "execute",
                "store_dir": ".ops/smartscripts",
                "params": bad_params,
            },
            tmp_path,
        )


def test_smartscript_run_dry_run_skips_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*, store_dir: Path) -> Any:
        raise AssertionError("SmartScriptRuntime must not be called in dry_run mode")

    monkeypatch.setattr("fractalpus.smartscripts.runtime.SmartScriptRuntime", _boom)
    monkeypatch.setattr(
        "fractalpus.smartscripts.runtime.get_skill_status",
        lambda *, skill_id, store_dir: {"skill_id": skill_id, "exists": True},
    )

    result = _tool_fractalpus_smartscript_run(
        {
            "skill_id": "pulse",
            "mode": "dry_run",
            "store_dir": ".ops/smartscripts",
            "params": {"x": 1},
        },
        tmp_path,
    )

    assert result["mode"] == "dry_run"
    assert result["validated"] is True
    assert result["skill_id"] == "pulse"


def test_smartscript_run_execute_propagates_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _factory(*, store_dir: Path) -> _RecordingRuntime:
        return _RecordingRuntime(store_dir=store_dir, error=RuntimeError("skill failed"))

    monkeypatch.setattr("fractalpus.smartscripts.runtime.SmartScriptRuntime", _factory)
    monkeypatch.setattr(
        "fractalpus.smartscripts.runtime.get_skill_status",
        lambda *, skill_id, store_dir: {"skill_id": skill_id, "exists": True},
    )

    with pytest.raises(RuntimeError, match="skill failed"):
        _tool_fractalpus_smartscript_run(
            {
                "skill_id": "pulse",
                "mode": "execute",
                "store_dir": ".ops/smartscripts",
                "params": {"x": 1},
            },
            tmp_path,
        )


def test_smartscript_run_real_runtime_accepts_inputs_keyword(tmp_path: Path) -> None:
    """Verify the real SmartScriptRuntime.run accepts inputs= without TypeError."""
    store = tmp_path / ".ops" / "smartscripts"
    store.mkdir(parents=True)
    result = _tool_fractalpus_smartscript_run(
        {
            "skill_id": "nonexistent_skill_5845",
            "mode": "execute",
            "store_dir": ".ops/smartscripts",
            "params": {"k": "v"},
        },
        tmp_path,
    )
    assert result["mode"] == "execute"
    assert result["skill_id"] == "nonexistent_skill_5845"
    assert isinstance(result["receipt"], dict)
