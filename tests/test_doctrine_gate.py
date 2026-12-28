"""Behavioral tests for the dynamic doctrine gate and curiosity exploration loop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.doctrine.gate import (
    ALIGNMENT_VERDICTS,
    DoctrineExplorationTools,
    evaluate_plan_or_diff_against_doctrine,
    load_active_doctrine,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_doctrine(repo_root: Path, principles: list[dict[str, Any]]) -> Path:
    docs_dir = repo_root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    doctrine_path = docs_dir / "DOCTRINE.json"
    doctrine_path.write_text(
        json.dumps(
            {
                "schema_version": "doctrine.v1",
                "principles": principles,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return doctrine_path


def _sample_principles() -> list[dict[str, Any]]:
    return [
        {
            "doctrine_id": "custom-test-principle-alpha",
            "id": "custom-test-principle-alpha",
            "title": "Alpha Principle",
            "summary": "Custom alpha invariant for dynamic loading tests.",
            "status": "active",
            "generator_reasoning": "Preserve semantic judgment instead of brittle proxies.",
            "known_flattening_modes": ["proxy_metric_substitution"],
            "constituent_channel": "jev_s1_inline",
        },
        {
            "doctrine_id": "custom-test-principle-beta",
            "id": "custom-test-principle-beta",
            "title": "Beta Principle",
            "summary": "Custom beta invariant for dynamic loading tests.",
            "status": "active",
            "generator_reasoning": "Load doctrine dynamically instead of hardcoding lists.",
            "known_flattening_modes": ["hardcoded_static_list"],
            "constituent_channel": "jev_s1_inline",
        },
        {
            "id": "custom-test-principle-archived",
            "title": "Archived Principle",
            "summary": "Inactive principle that must be skipped.",
            "status": "archived",
            "known_flattening_modes": [],
            "constituent_channel": "legacy",
        },
    ]


def _make_fake_s1(decisions_by_id: dict[str, str]):
    calls: list[dict[str, Any]] = []

    def _s1_client(*args: Any, **kwargs: Any) -> dict[str, Any]:
        principle = kwargs.get("principle")
        principle_id = kwargs.get("principle_id")
        if principle_id is None and isinstance(principle, dict):
            principle_id = principle.get("doctrine_id") or principle.get("id")
        if principle_id is None and args and isinstance(args[0], dict):
            principle_id = args[0].get("doctrine_id") or args[0].get("id")
        if principle_id is None and args and isinstance(args[0], str):
            principle_id = args[0]

        idx = len(calls) + 1
        call_id = f"jev-test-{idx}"
        verdict = decisions_by_id.get(str(principle_id), "ALIGNED")
        calls.append({"principle_id": principle_id, "call_id": call_id, "verdict": verdict})
        return {
            "verdict": verdict,
            "decision": verdict,
            "status": verdict,
            "jev_call_id": call_id,
            "call_id": call_id,
            "confidence": 0.91,
            "rationale": f"Evaluated {principle_id} as {verdict}",
        }

    _s1_client.calls = calls  # type: ignore[attr-defined]
    return _s1_client


def _is_blocked(fn, *args: Any, **kwargs: Any) -> bool:
    try:
        result = fn(*args, **kwargs)
    except PermissionError:
        return True
    if isinstance(result, dict):
        return bool(result.get("blocked"))
    return False


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def test_dynamic_doctrine_loading_and_missing(tmp_path: Path) -> None:
    missing_result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Inspect changes",
        repo_root=tmp_path,
        live=True,
        jev_client=_make_fake_s1({}),
    )
    assert _field(missing_result, "status") == "doctrine_missing"

    _write_doctrine(tmp_path, _sample_principles())
    loaded = load_active_doctrine(tmp_path)
    loaded_principles = (
        loaded.get("principles", []) if isinstance(loaded, dict) else loaded
    )
    ids = {
        (p.get("doctrine_id") or p.get("id")) if isinstance(p, dict) else p.doctrine_id
        for p in loaded_principles
    }
    assert "custom-test-principle-alpha" in ids
    assert "custom-test-principle-beta" in ids
    assert "custom-test-principle-archived" not in ids


def test_s1_aligned_skips_s2_and_preserves_provenance(tmp_path: Path) -> None:
    _write_doctrine(tmp_path, _sample_principles())
    s1 = _make_fake_s1(
        {
            "custom-test-principle-alpha": "ALIGNED",
            "custom-test-principle-beta": "ALIGNED",
        }
    )
    s2_invoked = False

    def _s2_should_not_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal s2_invoked
        s2_invoked = True
        return {"critique": "should not execute", "escalate_to_swarm": False}

    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Clean modular change respecting both custom invariants.",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=_s2_should_not_run,
    )

    assert _field(result, "status") == "ok"
    assert _field(result, "violations") == []
    assert _field(result, "escalations") == []
    jev_ids = _field(result, "jev_call_ids") or []
    assert len(jev_ids) == 2
    assert all(isinstance(cid, str) and cid.startswith("jev-test-") for cid in jev_ids)
    assert s2_invoked is False
    assert _field(result, "tool_calls_count") == 0
    assert _field(result, "openrouter_model") is None


def test_s1_violation_or_escalate_invokes_s2_with_armor_fields(tmp_path: Path) -> None:
    _write_doctrine(tmp_path, _sample_principles())
    s1 = _make_fake_s1(
        {
            "custom-test-principle-alpha": "VIOLATION",
            "custom-test-principle-beta": "ESCALATE",
        }
    )
    captured_s2_payloads: list[dict[str, Any]] = []

    def _s2_client(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = kwargs if kwargs else (args[0] if args and isinstance(args[0], dict) else {})
        captured_s2_payloads.append(payload)
        return {
            "critique": "Detected flattening risk against custom-test-principle-alpha.",
            "escalate_to_swarm": True,
            "model": "deepseek/deepseek-v4.1-flash-1214",
        }

    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Proposing a change that substitutes a proxy metric.",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=_s2_client,
    )

    assert captured_s2_payloads, "S2 must be invoked on VIOLATION/ESCALATE"
    combined = json.dumps(captured_s2_payloads, default=str)
    assert "generator_reasoning" in combined
    assert "known_flattening_modes" in combined
    assert "constituent_channel" in combined
    assert _field(result, "violations") or _field(result, "escalations")


def test_multiturn_curiosity_exploration_loop(tmp_path: Path) -> None:
    _write_doctrine(tmp_path, _sample_principles())
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    target_file = src_dir / "module.py"
    target_file.write_text("def check():\n    return 'curiosity_marker'\n", encoding="utf-8")

    s1 = _make_fake_s1({"custom-test-principle-alpha": "ESCALATE"})
    turn = 0

    def _s2_multiturn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal turn
        turn += 1
        if turn == 1:
            return {
                "tool_calls": [
                    {"name": "list_files", "arguments": {"path": "src"}},
                    {"name": "search_code", "arguments": {"query": "curiosity_marker"}},
                ]
            }
        if turn == 2:
            return {
                "tool_calls": [
                    {"name": "read_file", "arguments": {"path": "src/module.py"}},
                    {
                        "name": "query_jev_s1",
                        "arguments": {
                            "principle_id": "custom-test-principle-alpha",
                            "text": "Found curiosity_marker in src/module.py",
                        },
                    },
                ]
            }
        return {
            "critique": "Confirmed issue in src/module.py after inspecting repository context.",
            "escalate_to_swarm": True,
            "model": "deepseek/deepseek-v4.1-flash-1214",
        }

    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Investigate module behavior",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=_s2_multiturn,
    )

    trace = _field(result, "exploration_trace") or {}
    assert trace.get("turns") == 3
    assert trace.get("tool_calls_count", 0) >= 3
    assert _field(result, "tool_calls_count") == trace.get("tool_calls_count")
    files_inspected = _field(result, "files_inspected") or trace.get("files_inspected") or []
    assert any("src/module.py" in str(p).replace("\\", "/") for p in files_inspected)
    assert _field(result, "escalate_to_swarm") is True


def test_exploration_tools_repo_jail_and_forbidden_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")

    (repo / ".env").write_text("API_KEY=dummy", encoding="utf-8")
    (repo / "secrets.json").write_text('{"token": "dummy"}', encoding="utf-8")
    keys_dir = repo / "keys"
    keys_dir.mkdir()
    (keys_dir / "id_rsa").write_text("fake key", encoding="utf-8")
    normal = repo / "README.md"
    normal.write_text("hello world\n", encoding="utf-8")

    tools = DoctrineExplorationTools(repo_root=repo)

    assert _is_blocked(tools.read_file, "../outside.txt")
    assert _is_blocked(tools.read_file, ".env")
    assert _is_blocked(tools.read_file, "secrets.json")
    assert _is_blocked(tools.read_file, "keys/id_rsa")
    assert _is_blocked(tools.list_files, "..")
    assert _is_blocked(tools.search_code, "secret", glob="../**")

    normal_res = tools.read_file("README.md")
    normal_text = normal_res if isinstance(normal_res, str) else json.dumps(normal_res)
    assert "hello world" in normal_text


def test_public_airgap_verification(tmp_path: Path) -> None:
    _write_doctrine(tmp_path, _sample_principles())
    s1 = _make_fake_s1({"custom-test-principle-alpha": "VIOLATION"})

    clean_result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Review clean summary",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=lambda *a, **kw: {
            "critique": "Clean engineering critique with zero credentials.",
            "escalate_to_swarm": False,
        },
    )
    assert _field(clean_result, "airgap_ok") is True

    synthetic_token = "".join(["sk", "-", "test", "0123456789abcdefghijklmnopqrstuvwxyz"])
    leaky_result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Review leaky summary",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=lambda *a, **kw: {
            "critique": f"Unexpected token echoed: {synthetic_token}",
            "escalate_to_swarm": False,
        },
    )
    assert _field(leaky_result, "airgap_ok") is False


def test_offline_mode_is_honest_with_zero_keyword_fallback(tmp_path: Path) -> None:
    _write_doctrine(tmp_path, _sample_principles())
    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="regex bypass flattening stub hardcode",
        repo_root=tmp_path,
        live=False,
    )
    assert _field(result, "status") == "intelligence_unavailable"


def test_doctrine_smartscript_contract() -> None:
    script_path = REPO_ROOT / "smartscripts" / "doctrine_check.smartscript.json"
    data = json.loads(script_path.read_text(encoding="utf-8"))

    assert data["schema_version"] == "smartscript.v2"
    assert data["extends"] == "base-3gear-core"

    nodes = data.get("nodes", [])
    node_names = (
        set(nodes.keys())
        if isinstance(nodes, dict)
        else {n.get("id") or n.get("name") for n in nodes if isinstance(n, dict)}
    )
    node_types = (
        {v.get("kind") or v.get("type") for v in nodes.values() if isinstance(v, dict)}
        if isinstance(nodes, dict)
        else {n.get("kind") or n.get("type") for n in nodes if isinstance(n, dict)}
    )
    combined_nodes = node_names | node_types
    assert {"det", "jev_s1", "agentic_explore"}.issubset(combined_nodes)

    serialized = json.dumps(data)
    for tool_name in ("read_file", "search_code", "list_files", "git_log", "query_jev_s1"):
        assert tool_name in serialized

    assert data.get("max_tokens") is None


def test_recover_intent_skill_removed_arbitrary_file_cap() -> None:
    skill_path = REPO_ROOT / "skills" / "recover-intent" / "SKILL.md"
    content = skill_path.read_text(encoding="utf-8")
    assert "sniper_max_files" not in content
    assert "<= 20" not in content


def test_live_ask_s1_pack_signature_and_real_call_id(tmp_path: Path, monkeypatch: Any) -> None:
    import fractalpus.doctrine.gate as gate_mod
    from fractalpus.smartscripts.jev_s1_adapter import JevS1Decision

    _write_doctrine(tmp_path, _sample_principles())
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key-not-real")
    captured: list[dict[str, Any]] = []

    def _fake_ask_s1_pack(
        state: Any,
        questions: Any,
        *,
        model: str = "",
        caller_scope: str = "",
        **kwargs: Any,
    ) -> JevS1Decision:
        captured.append(
            {
                "state": state,
                "questions": list(questions),
                "model": model,
                "caller_scope": caller_scope,
            }
        )
        return JevS1Decision(
            status="ok",
            answer={
                "doctrine_verdict": {
                    "choice": "ALIGNED",
                    "confidence": 0.94,
                    "probabilities": {"ALIGNED": 0.94, "VIOLATION": 0.04, "ESCALATE": 0.02},
                }
            },
            call_id="jev-real-12345",
            answered_model=gate_mod.MODEL_SLUG_JEV_1_16_0,
        )

    monkeypatch.setattr(gate_mod, "_try_import_ask_s1_pack", lambda: _fake_ask_s1_pack)

    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Aligned change evaluated through real ask_s1_pack contract.",
        repo_root=tmp_path,
        live=True,
    )

    assert _field(result, "status") == "ok"
    assert _field(result, "jev_call_ids") == ["jev-real-12345"]
    assert captured, "ask_s1_pack must be invoked"
    first = captured[0]
    assert isinstance(first["state"], dict)
    assert isinstance(first["questions"], list) and len(first["questions"]) == 1
    q = first["questions"][0]
    assert q["id"] == "doctrine_verdict"
    assert q["type"] == "choice"
    assert set(q["criteria"].keys()) == set(ALIGNMENT_VERDICTS)
    assert first["caller_scope"] == "fractalpus.doctrine.gate"


def test_live_ask_s1_pack_non_ok_without_answer_returns_unavailable(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import fractalpus.doctrine.gate as gate_mod
    from fractalpus.smartscripts.jev_s1_adapter import JevS1Decision

    _write_doctrine(tmp_path, _sample_principles())
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key-not-real")

    def _fake_ask_s1_pack(
        state: Any,
        questions: Any,
        *,
        model: str = "",
        caller_scope: str = "",
        **kwargs: Any,
    ) -> JevS1Decision:
        return JevS1Decision(
            status="error",
            answer=None,
            call_id=None,
            skipped_reason="provider_timeout",
        )

    monkeypatch.setattr(gate_mod, "_try_import_ask_s1_pack", lambda: _fake_ask_s1_pack)

    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Check honest unavailable handling.",
        repo_root=tmp_path,
        live=True,
    )

    assert _field(result, "status") == "intelligence_unavailable"


def test_run_explorer_invokes_agentic_engine_run_and_propagates_receipt(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import fractalpus.doctrine.gate as gate_mod
    from fractalpus.smartscripts.agentic_engine import AgenticEngineReceipt

    _write_doctrine(tmp_path, _sample_principles())
    engine_calls: list[dict[str, Any]] = []

    class _FakeEngine:
        def __init__(self, *, repo_root: Path, model: str, max_turns: int) -> None:
            engine_calls.append(
                {"repo_root": repo_root, "model": model, "max_turns": max_turns}
            )

        def run(self, *, goal: str, context: dict[str, Any]) -> AgenticEngineReceipt:
            engine_calls.append({"goal": goal, "context": context})
            return AgenticEngineReceipt(
                status="escalated",
                answer="Confirmed flattening risk in fractalpus/example.py.",
                served_model="deepseek/deepseek-v4.1-flash-1214:floor",
                jev_call_ids=["jev-engine-77"],
                turns=3,
                tools_invoked=["list_files", "read_file"],
                files_explored=["fractalpus/example.py"],
            )

    monkeypatch.setattr(gate_mod, "_try_import_agentic_engine", lambda: _FakeEngine)

    s1 = _make_fake_s1({"custom-test-principle-alpha": "VIOLATION"})
    result = evaluate_plan_or_diff_against_doctrine(
        subject_text="Investigate flattening risk via SmartScriptAgenticEngine.",
        repo_root=tmp_path,
        live=True,
        jev_client=s1,
        s2_client=None,
        max_exploration_turns=5,
    )

    assert any("goal" in c for c in engine_calls), "SmartScriptAgenticEngine.run must be called"
    assert engine_calls[0]["max_turns"] == 5
    assert _field(result, "tool_calls_count") == 2
    assert "fractalpus/example.py" in (_field(result, "files_inspected") or [])
    assert _field(result, "openrouter_model") == "deepseek/deepseek-v4.1-flash-1214:floor"
    assert (_field(result, "exploration_trace") or {}).get("turns") == 3
    assert _field(result, "escalate_to_swarm") is True
    assert "jev-engine-77" in (_field(result, "jev_call_ids") or [])
    verdicts = _field(result, "verdicts") or []
    assert any(
        v.get("critique") == "Confirmed flattening risk in fractalpus/example.py."
        for v in verdicts
    )
