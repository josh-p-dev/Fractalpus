"""Behavioral coverage for live Antigravity records and CS request deadlines."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.bus_cells import cs_transport_cell as cs
from fractalpus.intent_archaeology.harvesters import antigravity as ag


def _turn(content, **kwargs):
    return {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "content": content,
        **kwargs,
    }


def _planner(**call):
    return {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "role": "assistant",
        "tool_calls": [call],
    }


def _write(brain, session, records, *, full=False):
    logs = brain / session / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / ("transcript_full.jsonl" if full else "transcript.jsonl")
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    return path


def test_hydrates_before_filtering_and_rejects_stale_empty_cache(
    tmp_path: Path,
) -> None:
    repo, brain = tmp_path / "target", tmp_path / "brain"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    session = "live"
    args = _planner(name="read_file", args={"Path": str(repo / "src" / "task.py")})
    stamp = "2026-01-10T12:13:14Z"
    compact = [
        _turn("Fix...", step_index=0, created_at=stamp, truncated_fields=["content"]),
        _turn("Worker...", step_index=1, truncated_fields=["content"]),
        args,
    ]
    full = _write(
        brain,
        session,
        [
            _turn(
                "<USER_REQUEST>Fix the sorting order</USER_REQUEST>",
                step_index=0,
                created_at=stamp,
            ),
            _turn(
                "<USER_REQUEST>Worker\n## Pre-Dispatch Binding\nInstructions</USER_REQUEST>",
                step_index=1,
            ),
            args,
        ],
        full=True,
    )
    _write(brain, session, compact)
    os.utime(full, (1_700_000_000, 1_700_000_000))
    result = ag.harvest_antigravity(repo, roots=[brain])
    assert [(p.text, p.timestamp_utc) for p in result.prompts] == [
        ("Fix the sorting order", stamp)
    ]
    assert result.prompts[0].source_file == full.as_posix()

    index = repo / ".ops" / "intent_archaeology" / ag.HARVEST_INDEX_FILENAME
    cache = json.loads(index.read_text(encoding="utf-8"))
    cache["schema_version"] = "AntigravityHarvestIndexV1"
    for entry in cache["entries"].values():
        entry["prompts"] = []
    index.write_text(json.dumps(cache), encoding="utf-8")
    assert ag.harvest_antigravity(repo, roots=[brain]).prompts == result.prompts


def test_only_explicit_human_turns_and_legacy_users(tmp_path: Path) -> None:
    repo, brain = tmp_path / "target", tmp_path / "brain"
    repo.mkdir()
    records = [
        _turn("Use a shorter name"),
        _turn("hook", is_system=True),
        *[
            _turn("synthetic", source=source, role="user")
            for source in ("SYSTEM_SDK", "SYSTEM", "MODEL", "AGENT", "TOOL", "unknown")
        ],
        _turn("system", type="SYSTEM_MESSAGE", role="user"),
        _turn("placeholder", type="GENERIC", source="MODEL"),
        _turn("/swarm run the child task"),
        _turn("[FRACTAL-TOPOLOGY GUARD] child task"),
        _turn("[SHIFT_HANDOFF] handoff"),
        {"type": "user_message", "content": "Keep old messages"},
        {"role": "user", "content": "Keep old roles"},
    ]
    _write(brain, "sidecar", records)
    (brain / "sidecar" / "session.json").write_text(
        json.dumps({"metadata": {"repo_root": str(repo)}}),
        encoding="utf-8",
    )
    result = ag.harvest_antigravity(repo, roots=[brain])
    assert [p.text for p in result.prompts] == [
        "Use a shorter name",
        "Keep old messages",
        "Keep old roles",
    ]


def test_context_and_tool_paths_are_evidence_but_free_text_is_not(
    tmp_path: Path,
) -> None:
    repo, brain = tmp_path / "target", tmp_path / "brain"
    repo.mkdir()
    context = f"Command Working Directory: {repo}"
    _write(
        brain,
        "system",
        [
            _turn("System context"),
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": context},
        ],
    )
    _write(
        brain,
        "metadata",
        [
            _turn(
                f"<USER_REQUEST>Metadata</USER_REQUEST><ADDITIONAL_METADATA>{context}</ADDITIONAL_METADATA>"
            ),
        ],
    )
    _write(
        brain,
        "tool",
        [
            _planner(arguments=json.dumps({"cwd": str(repo)})),
            _planner(
                args={"Path": str(Path.home() / ".gemini" / "skills" / "global.md")}
            ),
            _planner(args={"path": str(tmp_path / "Temp" / "log")}),
            _turn("Planner"),
        ],
    )
    _write(
        brain,
        "spoof",
        [
            _turn(f"<USER_REQUEST>{context}</USER_REQUEST>"),
            {"type": "GENERIC", "source": "MODEL", "content": context},
            _planner(args={"CommandLine": context}),
        ],
    )
    result = ag.harvest_antigravity(repo, roots=[brain])
    assert result.matching_sessions == 3
    assert {p.text for p in result.prompts} == {"System context", "Metadata", "Planner"}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("full_only", [False, True])
def test_foreign_git_tool_use_vetoes_session(
    tmp_path: Path, nested: bool, full_only: bool
) -> None:
    repo, brain = tmp_path / "target", tmp_path / "brain"
    foreign = (repo if nested else tmp_path) / "target-other"
    (foreign / ".git").mkdir(parents=True)
    repo.mkdir(exist_ok=True)
    local = _planner(args={"Path": str(repo / "file.txt")})
    other = _planner(arguments={"path": str(foreign / "src" / "file.txt")})
    full = _write(brain, "mixed", [local, _turn("Mixed"), other], full=True)
    os.utime(full, (1_700_000_000, 1_700_000_000))
    _write(brain, "mixed", [local, _turn("Mixed"), local if full_only else other])
    result = ag.harvest_antigravity(repo, roots=[brain])
    assert not result.prompts
    assert result.matching_sessions == 0


@pytest.mark.parametrize(
    ("method", "env", "explicit", "expected"),
    [
        ("CreateConversation", None, None, 120.0),
        ("GetConversation", None, None, 60.0),
        ("CreateConversation", "42.5", None, 42.5),
        ("Ping", "42.5", None, 42.5),
        ("CreateConversation", "42.5", 9.0, 9.0),
        ("CreateConversation", "invalid", None, 120.0),
        ("GetConversation", "inf", None, 60.0),
        ("Ping", "-1", None, 60.0),
    ],
)
def test_timeout_reaches_urlopen(monkeypatch, method, env, explicit, expected):
    name = "FRACTALPUS_CS_TIMEOUT_SECONDS"
    if env is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, env)
    bus = SimpleNamespace(_CS_CIRCUIT_NAME="test", get_cs_circuit_registry=lambda: None)
    monkeypatch.setattr(cs, "get_org_bus", lambda: bus)
    monkeypatch.setattr(
        cs, "resolve_cs_credentials", lambda **kw: ("localhost:9000", "test")
    )
    monkeypatch.setattr(cs, "publish_cs_endpoint", lambda *args, **kw: None)
    monkeypatch.setattr(cs, "_emit_cell_decision_effect", lambda **kw: None)
    observed = []

    def open_request(request, *, timeout):
        observed.append(timeout)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(cs.urllib.request, "urlopen", open_request)
    kwargs = {} if explicit is None else {"timeout": explicit}
    assert cs.call_cs(method, {}, **kwargs) == {"ok": True}
    assert observed == [expected]
