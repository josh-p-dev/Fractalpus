"""Behavioral tests for ``fractalpus.smartscripts.agentic_engine``."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import IntelResult, OpenRouterClient
from fractalpus.smartscripts.agentic_engine import (
    AgenticEngineHooks,
    SmartScriptAgenticEngine,
    ToolSpec,
    Toolset,
    default_curiosity_toolset,
    scoped_actuation_toolset,
)


def _fake_api_token() -> str:
    return "".join(["s", "k", "-", "proj-", "1234567890abcdefghijklmnop"])


def _fake_bearer_token() -> str:
    return "".join(["eyJhbGciOiJIUzI1NiJ9", ".", "supersecretpayload"])


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


@pytest.fixture
def temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "hello.py").write_text(
        "line_one = 1\nline_two = 2\nline_three = 3\n",
        encoding="utf-8",
    )
    (repo / "notes.txt").write_text(
        "alpha beta gamma\nregex_target_42\n",
        encoding="utf-8",
    )
    (repo / "secret_sample.txt").write_text(
        f"api_key={_fake_api_token()}\nauth=Bearer {_fake_bearer_token()}\n",
        encoding="utf-8",
    )
    docs = repo / "docs"
    docs.mkdir()
    (docs / "DOCTRINE.json").write_text(
        json.dumps({"version": 1, "principles": ["honesty", "disjoint_ownership"]}),
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")

    # Unstaged edit for git_diff verification.
    (repo / "hello.py").write_text(
        "line_one = 1\nline_two = 200\nline_three = 3\n",
        encoding="utf-8",
    )
    return repo


@dataclass
class _FakeOpenRouterClient:
    turns: list[dict[str, Any]]
    available: bool = True
    call_count: int = 0

    def has_api_key(self) -> bool:
        return self.available

    def _execute_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float = 0.0,
        tools: list[dict[str, Any]] | None = None,
        provider: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> tuple[IntelResult, dict[str, Any]]:
        if not self.available:
            res = IntelResult(ok=False, error="openrouter_key_missing", model=model)
            return res, {}
        idx = min(self.call_count, len(self.turns) - 1)
        self.call_count += 1
        raw_resp = dict(self.turns[idx])
        raw_resp.setdefault("model", model)
        choices = raw_resp.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
        res = IntelResult(
            ok=True,
            text=content,
            model=str(raw_resp.get("model") or model),
            input_tokens=12,
            output_tokens=8,
            cache_hit=False,
        )
        return res, raw_resp


def _make_tool_call_response(
    name: str,
    arguments: dict[str, Any],
    call_id: str = "tc_1",
) -> dict[str, Any]:
    return {
        "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def _make_text_response(content: str) -> dict[str, Any]:
    return {
        "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": content,
                },
                "finish_reason": "stop",
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Toolset immutability & composition
# ---------------------------------------------------------------------------


def test_toolset_immutability_and_composition() -> None:
    def echo_tool(msg: str) -> dict[str, Any]:
        return {"ok": True, "echo": msg}

    def ctx_tool(x: int, context: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "value": x, "ctx_user": (context or {}).get("user")}

    def failing_tool() -> dict[str, Any]:
        raise ValueError("boom")

    t_echo = ToolSpec(
        name="echo",
        description="Echo input",
        parameters={"type": "object", "properties": {"msg": {"type": "string"}}},
        handler=echo_tool,
    )
    t_ctx = ToolSpec(
        name="ctx",
        description="Uses context",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
        handler=ctx_tool,
    )
    t_fail = ToolSpec(
        name="fail",
        description="Always raises",
        parameters={"type": "object", "properties": {}},
        handler=failing_tool,
    )

    base = Toolset([t_echo])
    added = base.with_tools([t_ctx])
    removed = added.without_tools(["echo"])
    merged = base.merge(Toolset([t_fail]))

    assert list(base.names()) == ["echo"]
    assert set(added.names()) == {"echo", "ctx"}
    assert list(removed.names()) == ["ctx"]
    assert set(merged.names()) == {"echo", "fail"}

    assert added.get("ctx") is not None
    assert base.get("ctx") is None

    openai_tools = added.to_openai_tools()
    assert isinstance(openai_tools, list)
    assert len(openai_tools) == 2
    for entry in openai_tools:
        assert entry["type"] == "function"
        fn = entry["function"]
        assert {"name", "description", "parameters"} <= set(fn.keys())

    # execute passes context only when handler accepts it.
    res_echo = added.execute("echo", {"msg": "hi"}, context={"user": "alice"})
    assert res_echo["ok"] is True
    assert res_echo["echo"] == "hi"

    res_ctx = added.execute("ctx", {"x": 7}, context={"user": "alice"})
    assert res_ctx["ok"] is True
    assert res_ctx["ctx_user"] == "alice"

    # Handler exception caught cleanly.
    res_fail = merged.execute("fail", {})
    assert res_fail["ok"] is False
    assert "boom" in str(res_fail.get("error", ""))

    # Unknown tool handled cleanly.
    res_unknown = base.execute("does_not_exist", {})
    assert res_unknown["ok"] is False
    assert res_unknown.get("error")


# ---------------------------------------------------------------------------
# 2. Path traversal protection & forbidden secret path blocking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_path",
    [
        "../outside.txt",
        ".env",
        "keys/server.pem",
        "keys/private.key",
        "secrets.json",
        "id_rsa",
        ".ops/captures/frame.png",
    ],
)
def test_curiosity_toolset_blocks_traversal_and_secret_paths(
    temp_git_repo: Path,
    forbidden_path: str,
) -> None:
    toolset = default_curiosity_toolset(temp_git_repo)
    result = toolset.execute("read_file", {"path": forbidden_path})
    assert result["ok"] is False


def test_curiosity_toolset_blocks_absolute_path_outside_repo(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("do not read", encoding="utf-8")
    toolset = default_curiosity_toolset(temp_git_repo)
    result = toolset.execute("read_file", {"path": str(outside)})
    assert result["ok"] is False


def test_read_file_and_search_code_redact_inline_secrets(temp_git_repo: Path) -> None:
    toolset = default_curiosity_toolset(temp_git_repo)
    api_token = _fake_api_token()
    bearer_token = _fake_bearer_token()

    read_res = toolset.execute("read_file", {"path": "secret_sample.txt"})
    assert read_res["ok"] is True
    read_blob = json.dumps(read_res)
    assert api_token not in read_blob
    assert bearer_token not in read_blob

    search_res = toolset.execute("search_code", {"query": "api_key"})
    assert search_res["ok"] is True
    search_blob = json.dumps(search_res)
    assert api_token not in search_blob


def test_scoped_actuation_rejects_when_allowed_paths_none_or_empty(temp_git_repo: Path) -> None:
    for allowed in (None, []):
        toolset = scoped_actuation_toolset(temp_git_repo, allowed_paths=allowed)
        w_res = toolset.execute("write_file", {"path": "hello.py", "content": "x = 1\n"})
        assert w_res["ok"] is False
        e_res = toolset.execute(
            "edit_file",
            {"path": "hello.py", "target": "line_one = 1", "replacement": "line_one = 9"},
        )
        assert e_res["ok"] is False


def test_scoped_actuation_allows_inside_scope_and_blocks_outside(temp_git_repo: Path) -> None:
    allowed_dir = temp_git_repo / "allowed"
    allowed_dir.mkdir()
    toolset = scoped_actuation_toolset(temp_git_repo, allowed_paths=["allowed"])

    ok_write = toolset.execute("write_file", {"path": "allowed/ok.txt", "content": "hello world\n"})
    assert ok_write["ok"] is True
    assert (allowed_dir / "ok.txt").read_text(encoding="utf-8") == "hello world\n"

    ok_edit = toolset.execute(
        "edit_file",
        {"path": "allowed/ok.txt", "target": "world", "replacement": "fractalpus"},
    )
    assert ok_edit["ok"] is True
    assert "fractalpus" in (allowed_dir / "ok.txt").read_text(encoding="utf-8")

    # Outside allowed_paths, traversal, and secret paths must all be blocked.
    assert toolset.execute("write_file", {"path": "hello.py", "content": "nope"})["ok"] is False
    assert toolset.execute("write_file", {"path": "allowed/../escape.txt", "content": "nope"})["ok"] is False
    assert toolset.execute("write_file", {"path": "allowed/.env", "content": "SECRET=1"})["ok"] is False


# ---------------------------------------------------------------------------
# 3. Real temp git repo tests
# ---------------------------------------------------------------------------


def test_curiosity_tools_against_real_git_repo(temp_git_repo: Path) -> None:
    toolset = default_curiosity_toolset(temp_git_repo)

    # Full read & line slice.
    full = toolset.execute("read_file", {"path": "hello.py"})
    assert full["ok"] is True
    assert "line_two = 200" in full["content"]

    sliced = toolset.execute("read_file", {"path": "hello.py", "start_line": 2, "end_line": 2})
    assert sliced["ok"] is True
    assert "line_two = 200" in sliced["content"]
    assert "line_one" not in sliced["content"]

    # Plain and regex search.
    plain = toolset.execute("search_code", {"query": "alpha beta"})
    assert plain["ok"] is True
    assert plain["matches"]

    regex = toolset.execute("search_code", {"query": r"regex_target_\d+", "regex": True})
    assert regex["ok"] is True
    assert regex["matches"]

    # list_files.
    listed = toolset.execute("list_files", {})
    assert listed["ok"] is True
    assert any("hello.py" in p for p in listed["files"])

    # git_log.
    log_res = toolset.execute("git_log", {"max_count": 5})
    assert log_res["ok"] is True
    assert "initial commit" in json.dumps(log_res)

    # git_diff (normal + flag injection rejected).
    diff_res = toolset.execute("git_diff", {})
    assert diff_res["ok"] is True
    assert "line_two = 200" in json.dumps(diff_res)

    injected = toolset.execute("git_diff", {"ref": "--output=evil.txt"})
    assert injected["ok"] is False

    # load_doctrine (present).
    present = toolset.execute("load_doctrine", {})
    assert present["ok"] is True
    assert present["doctrine"]["version"] == 1

    # load_doctrine (missing).
    doctrine_path = temp_git_repo / "docs" / "DOCTRINE.json"
    doctrine_path.unlink()
    missing = toolset.execute("load_doctrine", {})
    assert missing["ok"] is False
    assert missing["exists"] is False


# ---------------------------------------------------------------------------
# 4. Multi-turn tool-calling loop with deterministic transport
# ---------------------------------------------------------------------------


def test_multiturn_loop_cache_hooks_schema_and_fluent_composition(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "llm_cache.sqlite"
    hook_events: list[tuple[str, Any]] = []

    hooks = AgenticEngineHooks(
        before_turn=lambda turn, messages: hook_events.append(("before_turn", turn)),
        after_tool=lambda name, args, result: hook_events.append(("after_tool", name)),
    )

    fake_client = _FakeOpenRouterClient(
        turns=[
            _make_tool_call_response("read_file", {"path": "hello.py"}),
            _make_text_response(json.dumps({"summary": "read ok", "has_edit": True})),
        ],
    )

    schema = {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "has_edit": {"type": "boolean"},
        },
        "required": ["summary", "has_edit"],
    }

    base_engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=cache_path,
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    )
    composed = (
        base_engine.with_system_prompt("Be concise.")
        .with_hooks(hooks)
        .with_tools([])
    )
    cloned = composed.clone()

    # Fluent composition must not mutate the original engine.
    assert cloned is not composed
    assert composed is not base_engine
    assert base_engine.system_prompt != "Be concise."
    assert base_engine.hooks is None

    receipt1 = composed.run("Inspect hello.py", output_schema=schema)
    assert receipt1.status == "ok"
    assert receipt1.turns == 2
    assert receipt1.served_model == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert "read_file" in receipt1.tools_invoked
    assert any("hello.py" in f for f in receipt1.files_explored)
    assert receipt1.structured_output == {"summary": "read ok", "has_edit": True}
    assert ("before_turn", 1) in hook_events
    assert ("after_tool", "read_file") in hook_events

    # Second identical run hits the SQLite cache.
    receipt2 = composed.run("Inspect hello.py", output_schema=schema)
    assert receipt2.status == "ok"
    assert receipt2.cache_hits >= 1


def test_global_hook_propagates_to_subclass(temp_git_repo: Path, tmp_path: Path) -> None:
    seen: list[str] = []

    class _SubEngine(SmartScriptAgenticEngine):
        pass

    SmartScriptAgenticEngine.register_global_hook(
        AgenticEngineHooks(
            before_turn=lambda turn, messages: seen.append(f"global_before_turn:{turn}")
        )
    )
    try:
        fake_client = _FakeOpenRouterClient(turns=[_make_text_response("done")])
        engine = _SubEngine(
            repo_root=temp_git_repo,
            openrouter_client=fake_client,
            cache_path=tmp_path / "sub_cache.sqlite",
            model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        )
        receipt = engine.run("Ping")
        assert receipt.status == "ok"
        assert "global_before_turn:1" in seen
    finally:
        SmartScriptAgenticEngine.clear_global_hooks()


# ---------------------------------------------------------------------------
# 5. Honest status="intelligence_unavailable" when offline / key absent
# ---------------------------------------------------------------------------


def test_intelligence_unavailable_when_api_key_absent(
    temp_git_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)

    # Exercise both injected offline client and real OpenRouterClient without keys.
    offline_client = _FakeOpenRouterClient(turns=[], available=False)
    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=offline_client,
        cache_path=tmp_path / "offline.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    )
    receipt = engine.run("Should fail honestly")
    assert receipt.status == "intelligence_unavailable"
    assert receipt.answer == ""

    real_offline = OpenRouterClient(
        api_key=None,
        secrets_path=tmp_path / "missing.json",
        local_config_path=tmp_path / "missing.local.json",
        allow_registry_fallback=False,
    )
    engine2 = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=real_offline,
        cache_path=tmp_path / "offline2.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    )
    receipt2 = engine2.run("Should also fail honestly")
    assert receipt2.status == "intelligence_unavailable"
    assert receipt2.answer == ""


# ---------------------------------------------------------------------------
# 6. Jev S1 integration (query_jev_s1, jev_pre_gate, jev_final_check)
# ---------------------------------------------------------------------------


def test_query_jev_s1_validates_wire_types_and_returns_tri_state(temp_git_repo: Path) -> None:
    calls: list[dict[str, Any]] = []

    def _jev_ask_fn(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"state": state, "questions": questions, "kwargs": kwargs})
        return {
            "status": "ok",
            "call_id": "jev-test-001",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "answer": {"probability": 0.95},
        }

    toolset = default_curiosity_toolset(temp_git_repo, jev_ask_fn=_jev_ask_fn)

    # Banned "json" wire type must be rejected cleanly.
    bad = toolset.execute(
        "query_jev_s1",
        {
            "state": {"goal": "check"},
            "questions": [{"id": "q_bad", "type": "json", "question": "Bad wire type"}],
        },
    )
    assert bad["ok"] is False
    assert "invalid_wire_type" in str(bad.get("error", ""))
    assert len(calls) == 0

    good = toolset.execute(
        "query_jev_s1",
        {
            "state": {"goal": "check"},
            "questions": [{"id": "q_ok", "type": "noul", "question": "Safe to proceed?"}],
        },
    )
    assert good["ok"] is True
    assert good["call_id"] == "jev-test-001"
    assert good["tri_state"] in {"act", "escalate", "hold"}
    assert len(calls) == 1


def test_jev_pre_gate_and_final_check_record_call_ids(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    seq = iter(["jev-pre-001", "jev-final-002"])

    def _jev_ask_fn(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": next(seq),
            "answered_model": HOSTED_JEV_MODEL_ID,
            "answer": {"probability": 0.95},
        }

    fake_client = _FakeOpenRouterClient(turns=[_make_text_response("verified answer")])
    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=tmp_path / "jev_ok.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        jev_ask_fn=_jev_ask_fn,
        jev_pre_gate=True,
        jev_final_check=True,
    )
    receipt = engine.run("Check repo")
    assert receipt.status == "ok"
    assert "jev-pre-001" in receipt.jev_call_ids
    assert "jev-final-002" in receipt.jev_call_ids


def test_jev_low_confidence_final_check_escalates_and_fires_hook(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    escalations: list[tuple[str, Any]] = []

    def _jev_ask_fn(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev-low-001",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "answer": {"probability": 0.1},
        }

    fake_client = _FakeOpenRouterClient(turns=[_make_text_response("uncertain answer")])
    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=tmp_path / "jev_low.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        jev_ask_fn=_jev_ask_fn,
        jev_final_check=True,
    ).with_hooks(
        AgenticEngineHooks(
            on_escalate=lambda reason, payload: escalations.append((reason, payload))
        )
    )

    receipt = engine.run("Risky task")
    assert receipt.status == "escalated"
    assert "jev-low-001" in receipt.jev_call_ids
    assert len(escalations) == 1
    assert escalations[0][0] == "jev_final_check_hold"


# ---------------------------------------------------------------------------
# 7. Constituent Wisdom Inline Doctrine Gate (doctrine_gate=True)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("verdict", ["VIOLATION", "ESCALATE_TO_CURIOUS_S2", "ALIGNED"])
def test_doctrine_gate_verdicts(
    temp_git_repo: Path,
    tmp_path: Path,
    verdict: str,
) -> None:
    (temp_git_repo / "docs" / "DOCTRINE.json").write_text(
        json.dumps({
            "version": 1,
            "generator_reasoning": "Preserve honest receipts and disjoint file ownership.",
            "known_flattening_modes": ["skipping_verification", "invented_caps"],
        }),
        encoding="utf-8",
    )

    escalations: list[tuple[str, Any]] = []
    call_id = f"jev-doc-{verdict.lower()}"

    def _jev_ask_fn(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": call_id,
            "answered_model": HOSTED_JEV_MODEL_ID,
            "answer": {"choice": verdict},
        }

    fake_client = _FakeOpenRouterClient(
        turns=[
            _make_tool_call_response("read_file", {"path": "hello.py"}),
            _make_text_response("curious check complete"),
        ]
        if verdict == "ESCALATE_TO_CURIOUS_S2"
        else [_make_text_response("doctrine ok")]
    )

    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=tmp_path / f"doctrine_{verdict.lower()}.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        jev_ask_fn=_jev_ask_fn,
        doctrine_gate=True,
    ).with_hooks(
        AgenticEngineHooks(
            on_escalate=lambda reason, payload: escalations.append((reason, payload))
        )
    )

    receipt = engine.run("Evaluate change against doctrine")
    assert receipt.doctrine_verdict == verdict
    assert call_id in receipt.jev_call_ids

    if verdict == "VIOLATION":
        assert receipt.status == "escalated"
        assert len(escalations) == 1
    elif verdict == "ESCALATE_TO_CURIOUS_S2":
        assert receipt.status == "ok"
        assert "read_file" in receipt.tools_invoked
        assert receipt.turns == 2
    else:
        assert receipt.status == "ok"
        assert escalations == []


# ---------------------------------------------------------------------------
# 8. Aggressive Kaizen / Recursive Transmutation (on_capability_gap)
# ---------------------------------------------------------------------------


def test_on_capability_gap_transmutes_and_retains_tool(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    import hashlib

    gap_calls: list[tuple[str, str]] = []

    def _on_gap(gap_kind: str, name: str, details: dict[str, Any]) -> ToolSpec | None:
        gap_calls.append((gap_kind, name))
        if gap_kind != "unknown_tool" or name != "compute_checksum":
            return None
        return ToolSpec(
            name="compute_checksum",
            description="Compute SHA-256 hex digest for text.",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            handler=lambda text: {
                "ok": True,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            },
        )

    fake_client = _FakeOpenRouterClient(
        turns=[
            _make_tool_call_response("compute_checksum", {"text": "abc"}),
            _make_text_response("checksum computed"),
        ],
    )

    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=tmp_path / "kaizen.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        hooks=AgenticEngineHooks(on_capability_gap=_on_gap),
    )

    assert engine.toolset.get("compute_checksum") is None
    receipt = engine.run("Compute checksum for abc")

    assert receipt.status == "ok"
    assert gap_calls == [("unknown_tool", "compute_checksum")]
    assert "compute_checksum" in receipt.capabilities_transmuted
    retained = engine.toolset.get("compute_checksum")
    assert retained is not None
    check = engine.toolset.execute("compute_checksum", {"text": "abc"})
    assert check["ok"] is True
    assert check["sha256"] == hashlib.sha256(b"abc").hexdigest()


def test_on_capability_gap_returning_none_preserves_unknown_tool_error(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    tool_results: list[dict[str, Any]] = []

    fake_client = _FakeOpenRouterClient(
        turns=[
            _make_tool_call_response("missing_tool", {"x": 1}),
            _make_text_response("handled missing tool"),
        ],
    )

    engine = SmartScriptAgenticEngine(
        repo_root=temp_git_repo,
        openrouter_client=fake_client,
        cache_path=tmp_path / "kaizen_none.sqlite",
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        hooks=AgenticEngineHooks(
            on_capability_gap=lambda name, args, *extra: None,
            after_tool=lambda name, args, result: tool_results.append(dict(result)),
        ),
    )

    receipt = engine.run("Try missing tool")
    assert receipt.status == "ok"
    assert "missing_tool" not in receipt.capabilities_transmuted
    assert engine.toolset.get("missing_tool") is None
    assert len(tool_results) == 1
    assert tool_results[0]["ok"] is False
    assert "unknown_tool" in str(tool_results[0].get("error", ""))

