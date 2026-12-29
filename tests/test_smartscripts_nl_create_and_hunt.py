"""Real, falsifiable behavioral tests for NL SmartScript creation, ask_question input forms, and script-hunt."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands, get_discovery_errors
from fractalpus.skill_prefs.store import save_skill_config
from fractalpus.smartscripts import dag, input_forms, nl_creator, script_hunter_cli


def _fake_api_token() -> str:
    # Construct dynamically so static secret scanners never flag test fixtures.
    return "sk" + "-" + "0123456789abcdef0123"


# ---------------------------------------------------------------------------
# 1. nl_creator tests
# ---------------------------------------------------------------------------


def test_nl_creator_deterministic_lint_and_summarize_diff() -> None:
    manifest = nl_creator.compile_nl_to_smartscript(
        "lint changed python files and summarize diff",
        offline=True,
    )
    assert manifest["schema_version"] == "smartscript.v2"
    assert manifest["compiler_mode"] == "deterministic_s0"
    assert manifest["compiler_fallback_reason"] == "offline_mode"

    plan = dag.lift_plan(manifest)
    assert len(plan.nodes) >= 3
    kinds = [n.kind for n in plan.nodes]
    assert "det" in kinds
    assert "embedded_s2" in kinds

    dry_run = nl_creator.dry_run_plan(manifest)
    assert dry_run["topo_order"] == list(plan.topo_order)
    assert dry_run["step_count"] == len(plan.nodes)

    cost = manifest["cost_estimate"]
    assert cost["s0_steps"] >= 1
    assert cost["s2_steps"] >= 1
    assert "S0" in cost["estimated_tier"] and "S2" in cost["estimated_tier"]

    checks = manifest["safety_checks"]
    assert checks
    assert all(c["status"] == "pass" for c in checks)


def test_nl_creator_multiclause_and_pytest_changed_tests() -> None:
    multi = nl_creator.compile_nl_to_smartscript(
        "check status and lint code then explain results",
        offline=True,
    )
    plan_multi = dag.lift_plan(multi)
    commands_multi = [str(n.spec.get("command") or "") for n in plan_multi.nodes if n.kind == "det"]
    assert any("git status" in c for c in commands_multi)
    assert any("ruff check" in c for c in commands_multi)
    assert any(n.kind == "embedded_s2" for n in plan_multi.nodes)

    pytest_manifest = nl_creator.compile_nl_to_smartscript(
        "run pytest on changed tests",
        offline=True,
    )
    plan_pytest = dag.lift_plan(pytest_manifest)
    commands_pytest = [str(n.spec.get("command") or "") for n in plan_pytest.nodes if n.kind == "det"]
    assert any("pytest" in c for c in commands_pytest)
    assert pytest_manifest["cost_estimate"]["s2_steps"] == 0
    assert pytest_manifest["cost_estimate"]["estimated_tier"] == "S0 ($0)"


def test_nl_creator_preview_diff_writes_zero_files_and_save_writes_atomically(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = nl_creator.main(
        [
            "lint changed python files and summarize diff",
            "--name",
            "lint-diff-check",
            "--repo-root",
            str(tmp_path),
            "--preview-diff",
            "--json",
            "--offline",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["saved"] is False
    assert payload["existed"] is False
    assert "--- /dev/null" in payload["diff"]
    assert "+++ .ops/smartscripts/custom/lint-diff-check.smartscript.json" in payload["diff"]

    custom_dir = tmp_path / nl_creator.CUSTOM_SMARTSCRIPTS_REL_DIR
    assert not custom_dir.exists()

    # Now explicitly save and confirm atomic file write + overwrite diff detection.
    saved = nl_creator.save_custom_smartscript(payload["manifest"], repo_root=tmp_path)
    assert saved.is_file()
    assert saved == custom_dir / "lint-diff-check.smartscript.json"
    loaded = json.loads(saved.read_text(encoding="utf-8"))
    dag.lift_plan(loaded)

    rc2 = nl_creator.main(
        [
            "run pytest on changed tests",
            "--name",
            "lint-diff-check",
            "--repo-root",
            str(tmp_path),
            "--preview-diff",
            "--json",
            "--offline",
        ]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["existed"] is True
    assert "--- .ops/smartscripts/custom/lint-diff-check.smartscript.json" in payload2["diff"]


@pytest.mark.parametrize(
    "unsafe_command",
    [
        "python -c \"eval('1+1')\"",
        "git push origin main --force",
        "rm -rf /",
        "cat .env",
    ],
)
def test_nl_creator_save_fails_closed_on_unsafe_commands(tmp_path: Path, unsafe_command: str) -> None:
    unsafe_manifest = {
        "schema_version": "smartscript.v2",
        "plan_id": "unsafe-test",
        "nodes": [
            {
                "id": "bad_step",
                "kind": "det",
                "depends_on": [],
                "spec": {"command": unsafe_command, "effect_class": "write"},
            }
        ],
    }
    with pytest.raises(dag.DagValidationError, match="unsafe SmartScript"):
        nl_creator.save_custom_smartscript(unsafe_manifest, repo_root=tmp_path)
    assert not (tmp_path / nl_creator.CUSTOM_SMARTSCRIPTS_REL_DIR).exists()


def test_nl_creator_openrouter_s2_contract_zero_invented_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_init: dict[str, Any] = {}
    captured_call: dict[str, Any] = {}

    class FakeOpenRouterClient:
        def __init__(self, **kwargs: Any) -> None:
            captured_init.update(kwargs)

        def ask_json(self, prompt: str, **kwargs: Any) -> Any:
            captured_call["prompt"] = prompt
            captured_call.update(kwargs)
            return SimpleNamespace(
                ok=True,
                model="deepseek/deepseek-v4.1-flash-1214:floor",
                parsed_json={
                    "schema_version": "smartscript.v2",
                    "plan_id": "s2-lint",
                    "name": "S2 Lint Flow",
                    "nodes": [
                        {
                            "id": "run_ruff",
                            "kind": "det",
                            "depends_on": [],
                            "spec": {"command": "ruff check .", "effect_class": "read", "idempotent": True},
                        }
                    ],
                },
            )

    monkeypatch.setattr(
        "fractalpus.intel.openrouter_client.resolve_openrouter_key",
        lambda **kwargs: "test-key-not-real",
    )
    monkeypatch.setattr(
        "fractalpus.intel.openrouter_client.OpenRouterClient",
        FakeOpenRouterClient,
    )

    manifest = nl_creator.compile_nl_to_smartscript("lint python code", offline=False)
    assert manifest["compiler_mode"] == "openrouter_s2"
    assert manifest["compiler_fallback_reason"] is None
    assert captured_init.get("daily_budget_usd") is None
    assert "max_tokens" not in captured_call
    assert "reasoning" not in captured_call
    assert captured_call.get("model") == nl_creator.DEFAULT_NL_CREATOR_MODEL


@pytest.mark.parametrize(
    ("fake_response", "expected_reason_prefix"),
    [
        (
            SimpleNamespace(ok=True, model="m", parsed_json=None),
            "openrouter_invalid_json_object",
        ),
        (
            SimpleNamespace(
                ok=True,
                model="m",
                parsed_json={
                    "schema_version": "smartscript.v2",
                    "plan_id": "cyclic",
                    "nodes": [
                        {"id": "a", "kind": "det", "depends_on": ["b"], "spec": {"command": "echo a"}},
                        {"id": "b", "kind": "det", "depends_on": ["a"], "spec": {"command": "echo b"}},
                    ],
                },
            ),
            "invalid_s2_dag:",
        ),
        (
            SimpleNamespace(
                ok=True,
                model="m",
                parsed_json={
                    "schema_version": "smartscript.v2",
                    "plan_id": "unsafe",
                    "nodes": [
                        {"id": "a", "kind": "det", "depends_on": [], "spec": {"command": "git push --force"}},
                    ],
                },
            ),
            "s2_safety_check_failed:",
        ),
    ],
)
def test_nl_creator_openrouter_s2_fallback_transparency(
    fake_response: Any,
    expected_reason_prefix: str,
) -> None:
    class FakeClient:
        def ask_json(self, prompt: str, **kwargs: Any) -> Any:
            return fake_response

    manifest = nl_creator.compile_nl_to_smartscript(
        "lint changed python files",
        openrouter_client=FakeClient(),
        offline=False,
    )
    assert manifest["compiler_mode"] == "deterministic_s0"
    assert str(manifest["compiler_fallback_reason"]).startswith(expected_reason_prefix)
    dag.lift_plan(manifest)


# ---------------------------------------------------------------------------
# 2. input_forms tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pack_id",
    [
        "podcast-studio",
        "dev-diff-review",
        "ci-unblock",
        "media-pr-explainer",
        "quality-slop-audit",
    ],
)
def test_input_forms_real_catalog_packs_valid(pack_id: str) -> None:
    form = input_forms.build_input_form_for_pack(pack_id)
    assert form["questions"], f"Expected non-empty questions for {pack_id}"
    assert input_forms.validate_ask_question_payload(form) == []


def test_input_forms_zero_input_blind_council() -> None:
    empty_form = input_forms.build_input_form_for_pack("blind-council", include_empty_confirm=False)
    assert empty_form["questions"] == []
    assert input_forms.validate_ask_question_payload(empty_form) == []

    confirm_form = input_forms.build_input_form_for_pack("blind-council", include_empty_confirm=True)
    assert len(confirm_form["questions"]) == 1
    assert input_forms.validate_ask_question_payload(confirm_form) == []


def test_validate_ask_question_payload_catches_invalid_cases() -> None:
    valid = {
        "questions": [
            {
                "question": "Pick mode?",
                "options": ["(Recommended) Fast", "Thorough"],
                "is_multi_select": False,
            }
        ]
    }
    assert input_forms.validate_ask_question_payload(valid) == []

    # Wrong keys
    err_keys = input_forms.validate_ask_question_payload(
        {"questions": [{"question": "Q?", "options": ["(Recommended) A", "B"], "extra": 1}]}
    )
    assert any("missing required keys" in e for e in err_keys)
    assert any("unexpected keys" in e for e in err_keys)

    # Numbered option
    err_num = input_forms.validate_ask_question_payload(
        {"questions": [{"question": "Q?", "options": ["(Recommended) A", "2. B"], "is_multi_select": False}]}
    )
    assert any("unnumbered" in e for e in err_num)

    # Literal Other
    err_other = input_forms.validate_ask_question_payload(
        {"questions": [{"question": "Q?", "options": ["(Recommended) A", "Other"], "is_multi_select": False}]}
    )
    assert any("Other" in e for e in err_other)

    # Missing Recommended prefix on option 0
    err_missing_rec = input_forms.validate_ask_question_payload(
        {"questions": [{"question": "Q?", "options": ["A", "B"], "is_multi_select": False}]}
    )
    assert any("must start with" in e for e in err_missing_rec)

    # Duplicate Recommended prefix
    err_dup_rec = input_forms.validate_ask_question_payload(
        {
            "questions": [
                {
                    "question": "Q?",
                    "options": ["(Recommended) A", "(Recommended) B"],
                    "is_multi_select": False,
                }
            ]
        }
    )
    assert any("only option 0 may be recommended" in e for e in err_dup_rec)

    # Fewer than 2 options
    err_len = input_forms.validate_ask_question_payload(
        {"questions": [{"question": "Q?", "options": ["(Recommended) OnlyOne"], "is_multi_select": False}]}
    )
    assert any("at least 2 options" in e for e in err_len)

    # Secret value
    err_secret = input_forms.validate_ask_question_payload(
        {
            "questions": [
                {
                    "question": "Use key?",
                    "options": [f"(Recommended) {_fake_api_token()}", "No"],
                    "is_multi_select": False,
                }
            ]
        }
    )
    assert any("secret-like" in e for e in err_secret)


def test_input_forms_hydrates_skill_prefs_and_promotes_recommended(tmp_path: Path) -> None:
    save_skill_config(
        "podcast",
        {"host_count": 3, "tts_provider": "os_native"},
        scope="repo",
        repo_root=tmp_path,
        mark_onboarded=True,
    )
    form = input_forms.build_input_form_for_pack(
        "podcast-studio",
        repo_root=tmp_path,
        skill_name="podcast",
        include_all_rounds=True,
    )
    assert input_forms.validate_ask_question_payload(form) == []

    keys = form["metadata"]["keys"]
    assert "host_count" in keys
    assert "tts_provider" in keys

    host_idx = keys.index("host_count")
    host_opts = form["questions"][host_idx]["options"]
    assert host_opts[0].startswith("(Recommended) ")
    assert form["metadata"]["value_maps"]["host_count"][host_opts[0]] == 3
    assert all(not o.startswith("(Recommended) ") for o in host_opts[1:])

    tts_idx = keys.index("tts_provider")
    tts_opts = form["questions"][tts_idx]["options"]
    assert tts_opts[0].startswith("(Recommended) ")
    assert form["metadata"]["value_maps"]["tts_provider"][tts_opts[0]] == "os_native"
    assert all(not o.startswith("(Recommended) ") for o in tts_opts[1:])


def test_input_forms_multi_select_params_inference_and_secret_filtering() -> None:
    manifest = {
        "id": "custom-multi",
        "input_schema": {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "description": "Select targets to scan",
                    "items": {"enum": ["api", "web", "cli"]},
                },
                "api_key": {
                    "type": "string",
                    "description": "Secret API key should be ignored",
                },
                "token_value": {
                    "type": "string",
                    "default": _fake_api_token(),
                },
            },
        },
    }
    form = input_forms.build_input_form(manifest)
    assert input_forms.validate_ask_question_payload(form) == []
    assert form["metadata"]["keys"] == ["targets"]
    assert form["questions"][0]["is_multi_select"] is True

    params_manifest = {
        "id": "params-dict-script",
        "params": {
            "dry_run": True,
            "max_retries": 2,
            "api_token": "should-be-filtered",
        },
    }
    params_form = input_forms.build_input_form(params_manifest)
    assert input_forms.validate_ask_question_payload(params_form) == []
    assert "api_token" not in params_form["metadata"]["keys"]
    assert "dry_run" in params_form["metadata"]["keys"]
    assert "max_retries" in params_form["metadata"]["keys"]


# ---------------------------------------------------------------------------
# 3. script_hunter_cli & script_hunt_cmd tests
# ---------------------------------------------------------------------------


def _write_realistic_trace(trace_path: Path) -> None:
    fake_tok = _fake_api_token()
    events = [
        # Session 1: noise + real 3-step workflow
        {"session_id": "s1", "command_skeleton": "Set-Location D:/repo", "exit_code": 0},
        {"session_id": "s1", "command_skeleton": "git status --short", "exit_code": 0},
        {"session_id": "s1", "command_skeleton": "ruff check src/", "exit_code": 0},
        {"session_id": "s1", "command_skeleton": "pytest -q tests/", "exit_code": 0},
        {"session_id": "s1", "command_skeleton": "Write-Host done", "exit_code": 0},
        # Session 2: POSIX noise + same real 3-step workflow
        {"session_id": "s2", "command_skeleton": "cd /repo", "exit_code": 0},
        {"session_id": "s2", "command_skeleton": "echo start", "exit_code": 0},
        {"session_id": "s2", "command_skeleton": "git status --short", "exit_code": 0},
        {"session_id": "s2", "command_skeleton": "ruff check src/", "exit_code": 0},
        {"session_id": "s2", "command_skeleton": "pytest -q tests/", "exit_code": 0},
        {"session_id": "s2", "command_skeleton": "cls", "exit_code": 0},
        # Session 3/4: repeated forbidden workflow (must be rejected)
        {"session_id": "s3", "command_skeleton": "cat .env", "exit_code": 0},
        {"session_id": "s3", "command_skeleton": "git push --force origin main", "exit_code": 0},
        {"session_id": "s4", "command_skeleton": "cat .env", "exit_code": 0},
        {"session_id": "s4", "command_skeleton": "git push --force origin main", "exit_code": 0},
        {"session_id": "s5", "command_skeleton": f"echo {fake_tok}", "exit_code": 0},
        {"session_id": "s5", "command_skeleton": "Get-Location", "exit_code": 0},
        {"session_id": "s5", "command_skeleton": "Write-Output ok", "exit_code": 0},
    ]
    trace_path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def test_script_hunter_ranks_real_workflow_filters_noise_and_is_read_only(tmp_path: Path) -> None:
    trace_path = tmp_path / "cognitive_traces.jsonl"
    _write_realistic_trace(trace_path)
    before_files = set(tmp_path.rglob("*"))

    report = script_hunter_cli.hunt_candidates(trace_path=trace_path, repo_root=tmp_path)
    after_files = set(tmp_path.rglob("*"))

    assert before_files == after_files
    assert report["read_only"] is True
    assert report["writes_performed"] == 0
    assert report["noise_filtered"] >= 7
    assert report["rejected_forbidden"] >= 1
    assert report["candidates"]

    top = report["candidates"][0]
    assert top["steps"] == ["git status --short", "ruff check src/", "pytest -q tests/"]
    assert top["occurrences"] == 2
    assert top["distinct_sessions"] == 2
    assert top["candidate_id"].startswith("cand-")

    # Deterministic ID across repeated runs.
    report2 = script_hunter_cli.hunt_candidates(trace_path=trace_path, repo_root=tmp_path)
    assert report2["candidates"][0]["candidate_id"] == top["candidate_id"]


def test_script_hunter_approve_consent_gate_and_fail_closed(tmp_path: Path) -> None:
    trace_path = tmp_path / "cognitive_traces.jsonl"
    out_dir = tmp_path / "approved"
    _write_realistic_trace(trace_path)

    with pytest.raises(ValueError, match="Candidate not found"):
        script_hunter_cli.approve_candidate(
            "cand-doesnotexist",
            trace_path=trace_path,
            repo_root=tmp_path,
            output_dir=out_dir,
        )
    assert not out_dir.exists()

    report = script_hunter_cli.hunt_candidates(trace_path=trace_path, repo_root=tmp_path)
    cid = report["candidates"][0]["candidate_id"]

    approved = script_hunter_cli.approve_candidate(
        cid,
        trace_path=trace_path,
        repo_root=tmp_path,
        output_dir=out_dir,
    )
    assert approved["status"] == "approved"
    manifest_path = Path(approved["manifest_path"])
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dag.lift_plan(manifest)


def test_script_hunt_cli_end_to_end_and_discovery(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = discover_commands(reload=True)
    assert "script-hunt" in commands
    errors = get_discovery_errors()
    assert not any("script_hunt_cmd" in str(err) for err in errors)

    trace_path = tmp_path / "cognitive_traces.jsonl"
    out_dir = tmp_path / "out"
    _write_realistic_trace(trace_path)

    rc_hunt = cli_main(["script-hunt", "--trace", str(trace_path), "--json"])
    assert rc_hunt == 0
    hunt_out = json.loads(capsys.readouterr().out)
    assert hunt_out["writes_performed"] == 0
    assert not out_dir.exists()
    cid = hunt_out["candidates"][0]["candidate_id"]

    rc_bad = cli_main(["script-hunt", "--trace", str(trace_path), "--approve", "cand-missing", "--json"])
    assert rc_bad == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["status"] == "error"

    rc_approve = cli_main(
        [
            "script-hunt",
            "--trace",
            str(trace_path),
            "--approve",
            cid,
            "--output-dir",
            str(out_dir),
            "--json",
        ]
    )
    assert rc_approve == 0
    approve_out = json.loads(capsys.readouterr().out)
    assert approve_out["status"] == "approved"
    assert Path(approve_out["manifest_path"]).is_file()

    # Existing `fractalpus script --help` must remain untouched and exit 0.
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["script", "--help"])
    assert exc_info.value.code == 0
