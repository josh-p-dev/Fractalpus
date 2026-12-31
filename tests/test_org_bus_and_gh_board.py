"""Mocked end-to-end tests for scripts/org_bus.py and scripts/gh_board.py.

All external boundaries (Antigravity ConversationService RPC, gh CLI subprocess,
network, and environment variables) are cleanly mocked using pytest monkeypatch
and temporary directories. Zero live network or API calls are made.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402
import org_bus  # noqa: E402
import pcp_engine  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "FRACTALPUS_USER_CONFIG",
        str(tmp_path / "nonexistent_user_config.json"),
    )


def _write_repo_config(repo: Path, data: dict[str, Any], filename: str = "fractalpus.json") -> Path:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg_path = ops / filename
    cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cfg_path


def _clear_org_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_BANNED_MODELS",
        "PLUGIN_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


def _valid_handoff_payload(cid: str = "cid-handoff-1") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "shift_id": "l2-core-shift-1",
        "role_level": "L2",
        "conversation_id": cid,
        "parent_conversation_id": "cid-parent-1",
        "handoff_utc": "2026-12-18T18:00:00Z",
        "trigger_level": "yellow",
        "trigger_reasons": ["phase_boundary"],
        "original_intent_verbatim": "Finish mocked E2E tests.",
        "verified_receipts": ["pytest tests -v: green"],
        "active_state": {"branch": "feat/demo"},
        "rejected_paths": ["Skipping mocks"],
        "unresolved_tensions": ["Check live RPC integration separately"],
        "first_three_moves": [
            "Read SHIFT_HANDOFF.md",
            "Check git status",
            "Run targeted pytest",
        ],
    }


def _valid_done_payload(
    *,
    slot: str = "l2_demo",
    cid: str = "cid-done-1",
    deliverable: Path,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "slot": slot,
        "status": "completed",
        "conversation_id": cid,
        "deliverable_path": str(deliverable),
        "completed_utc": "2026-12-18T18:05:00Z",
    }
    if extra:
        payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# org_bus.py E2E tests
# ---------------------------------------------------------------------------


def test_org_bus_resolve_project_id_precedence_and_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()

    # Error message points users to .ops/fractalpus.json (and notes legacy compat)
    with pytest.raises(RuntimeError) as exc_info:
        org_bus.resolve_project_id("", cwd=empty_repo)
    msg = str(exc_info.value)
    assert ".ops/fractalpus.json" in msg
    assert "ORG_CONFIG.json" in msg

    # Legacy .ops/ORG_CONFIG.json still works
    legacy_repo = tmp_path / "legacy_repo"
    _write_repo_config(legacy_repo, {"antigravity_project_id": "proj-legacy-1"}, filename="ORG_CONFIG.json")
    assert org_bus.resolve_project_id("", cwd=legacy_repo) == "proj-legacy-1"

    # Modern .ops/fractalpus.json overrides legacy ORG_CONFIG.json
    _write_repo_config(legacy_repo, {"antigravity_project_id": "proj-modern-2"}, filename="fractalpus.json")
    assert org_bus.resolve_project_id("", cwd=legacy_repo) == "proj-modern-2"

    # Manifest fallback when repo has no project id
    assert org_bus.resolve_project_id("", manifest={"project_id": "proj-manifest-3"}, cwd=empty_repo) == "proj-manifest-3"

    # Env overrides repo config
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-env-4")
    assert org_bus.resolve_project_id("", cwd=legacy_repo) == "proj-env-4"

    # Explicit overrides env
    assert org_bus.resolve_project_id("proj-explicit-5", cwd=legacy_repo) == "proj-explicit-5"


def test_org_bus_launch_one_help_references_fractalpus_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "launch-one", "--help"])
    with pytest.raises(SystemExit) as exc_info:
        org_bus.main()
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert ".ops/fractalpus.json" in out


def test_org_bus_launch_one_happy_path_and_repo_root_project_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "antigravity_project_id": "proj-from-repo-root",
            "github": {"repo": "acme/demo-app", "enforce_issue_binding": True},
        },
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    brief = tmp_path / "brief.md"
    brief.write_text("/swarm\n# Task\nDo work.\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"
    registry = tmp_path / "registry.json"

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "UpdateConversation":
            return {"ok": True}
        assert method == "CreateConversation"
        return {
            "conversation": {
                "id": "cid-launch-one-1",
                "model": payload["model"],
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
        }

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_qa",
            "--title",
            "L2-QA: Tests",
            "--level",
            "L2",
            "--role",
            "builder",
            "--tags",
            "l2,qa",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(out_dir),
            "--registry-json",
            str(registry),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--epic",
            "4",
            "--issue",
            "12",
            "--parent-cid",
            "cid-l1-parent",
            "--pcp-pin",
            "Keep tests mocked",
        ],
    )

    rc = org_bus.main()
    assert rc == 0

    # Mocked RPC received expected payload resolved from --repo-root/.ops/fractalpus.json
    create_calls = [(m, p) for m, p in calls if m == "CreateConversation"]
    assert len(create_calls) == 1
    method, payload = create_calls[0]
    assert method == "CreateConversation"
    assert payload["projectId"] == "proj-from-repo-root"
    assert payload["title"] == "L2-QA: Tests"
    assert isinstance(payload["model"], str) and payload["model"]
    org_bus.validate_child_model(payload["model"], allow_l0=False, cwd=repo)
    assert payload["tags"] == ["l2", "qa"]
    assert isinstance(payload["prompt"], list) and len(payload["prompt"]) == 1
    prompt_text = payload["prompt"][0]["text"]
    assert prompt_text.startswith(("[swarm](slashCommand;swarm)\n# Task\nDo work.\n", "/swarm\n# Task\nDo work.\n"))
    assert "## Closeout Protocol (PUSH — NEVER POLL)" in prompt_text
    assert 'Recipient="cid-l1-parent"' in prompt_text
    pin_calls = [(m, p) for m, p in calls if m == "UpdateConversation"]
    assert len(pin_calls) == 1
    assert pin_calls[0][1]["annotations"]["pinned"] is False
    assert pin_calls[0][1]["annotations"]["archived"] is False

    # Registry JSON updated atomically with conversation_id & PCP metadata
    reg_data = json.loads(registry.read_text(encoding="utf-8"))
    assert reg_data["project_id"] == "proj-from-repo-root"
    assert len(reg_data["conversations"]) == 1
    rec = reg_data["conversations"][0]
    assert rec["slot"] == "l2_qa"
    assert rec["conversation_id"] == "cid-launch-one-1"
    assert rec["pcp_level"] == "L2"
    assert rec["pcp_role"] == "builder"
    assert Path(rec["pcp_card_path"]).is_file()

    # stdout JSON matches registry record
    stdout_rec = json.loads(capsys.readouterr().out)
    assert stdout_rec["conversation_id"] == "cid-launch-one-1"

    # Shift card & index contain bound GitHub Epic/Issue and pin
    card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
    assert card["conversation_id"] == "cid-launch-one-1"
    assert card["epic_issue"] == "4"
    assert card["ticket_issue"] == "12"
    assert card["parent_conversation_id"] == "cid-l1-parent"
    assert card["custom_pins"] == ["Keep tests mocked"]
    assert (shifts_dir / "cid-launch-one-1.json").is_file()


def test_org_bus_launch_one_gh_issue_binding_and_no_gh_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "antigravity_project_id": "proj-gh-1",
            "github": {"repo": "acme/demo-app", "enforce_issue_binding": True},
        },
    )
    brief = tmp_path / "brief.md"
    brief.write_text("# Brief\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"

    called = {"count": 0}

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        called["count"] += 1
        return {"conversation": {"id": f"cid-{called['count']}", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    base_argv = [
        "org_bus.py",
        "launch-one",
        "--slot",
        "l2_task",
        "--title",
        "L2 Task",
        "--level",
        "L2",
        "--brief-file",
        str(brief),
        "--output-dir",
        str(out_dir),
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
    ]

    # Missing both --epic and --issue fails before RPC call with structured BusUserError (exit 2)
    monkeypatch.setattr(sys, "argv", base_argv)
    assert org_bus.main() == 2
    assert called["count"] == 0
    err = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error_type"] == "BusUserError"
    assert "missing --epic and --issue" in err["error"]

    # Missing --issue only fails with structured BusUserError (exit 2)
    monkeypatch.setattr(sys, "argv", base_argv + ["--epic", "4"])
    assert org_bus.main() == 2
    assert called["count"] == 0
    err = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error_type"] == "BusUserError"
    assert "missing --issue" in err["error"]

    # Missing --epic only fails with structured BusUserError (exit 2)
    monkeypatch.setattr(sys, "argv", base_argv + ["--issue", "12"])
    assert org_bus.main() == 2
    assert called["count"] == 0
    err = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error_type"] == "BusUserError"
    assert "missing --epic" in err["error"]

    # --no-gh-issue allows repo-meta chore launch without --epic/--issue
    monkeypatch.setattr(sys, "argv", base_argv + ["--no-gh-issue"])
    assert org_bus.main() == 0
    assert called["count"] == 1


def test_org_bus_launch_manifest_skips_active_and_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-manifest-run"})
    brief = tmp_path / "brief.md"
    brief.write_text("# Manifest Brief\n", encoding="utf-8")
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"
    shifts_dir = tmp_path / "shifts"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "parent_conversation_id": "cid-l0",
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l1_existing",
                        "title": "Existing L1",
                        "level": "L1",
                        "brief_path": str(brief),
                        "output_dir": str(out_a),
                        "conversation_id": "cid-already-active",
                    },
                    {
                        "slot": "l2_new",
                        "title": "New L2",
                        "level": "L2",
                        "brief_path": str(brief),
                        "output_dir": str(out_b),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    calls: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        calls.append(payload)
        return {"conversation": {"id": "cid-new-2", "model": payload["model"], "state": {"runState": "RUNNING"}}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
        ],
    )
    assert org_bus.main() == 0
    assert len(calls) == 1
    assert calls[0]["title"] == "New L2"

    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_slot = {c["slot"]: c for c in updated["conversations"]}
    assert by_slot["l1_existing"]["conversation_id"] == "cid-already-active"
    assert by_slot["l2_new"]["conversation_id"] == "cid-new-2"
    assert Path(by_slot["l2_new"]["pcp_card_path"]).is_file()


@pytest.mark.parametrize(
    "bad_model",
    [
        "gemini-flash-lite",
        "gemini_flash_lite_preview",
        "claude-sonnet-4",
        "anthropic-opus-4",
    ],
)
def test_org_bus_universal_banned_models_rejected_everywhere(
    bad_model: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_config.json"))
    for var in ("FRACTALPUS_CONFIG", "FRACTALPUS_BANNED_MODELS", "FRACTALPUS_BANNED_MODELS_MODE", "FRACTALPUS_UNBAN_MODELS"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError, match="forbidden"):
        org_bus.validate_child_model(bad_model, allow_l0=False, cwd=tmp_path)
    with pytest.raises(ValueError, match="forbidden"):
        org_bus.validate_child_model(bad_model, allow_l0=True, cwd=tmp_path)


def test_org_bus_child_only_model_and_allow_l0_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_config.json"))
    for var in ("FRACTALPUS_CONFIG", "FRACTALPUS_BANNED_MODELS", "FRACTALPUS_BANNED_MODELS_MODE", "FRACTALPUS_UNBAN_MODELS"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "antigravity_project_id": "proj-models",
            "models": {
                "l0": "synth-l0-alpha",
                "l1": "synth-child-model",
                "l2": "synth-child-model",
                "l3": "synth-child-model",
                "worker": "synth-child-model",
            },
            "banned_models": {
                "universal_substrings": ["flash_lite", "flash-lite", "claude", "anthropic", "opus", "sonnet", "haiku"],
                "child_only_substrings": ["synth-l0-"],
            },
        },
    )
    brief = tmp_path / "brief.md"
    brief.write_text("# Model Test\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"

    # Child-only models rejected without allow_l0, allowed with allow_l0=True
    for l0_only_model in ("synth-l0-alpha",):
        with pytest.raises(ValueError, match="forbidden"):
            org_bus.validate_child_model(l0_only_model, allow_l0=False, cwd=repo)
        org_bus.validate_child_model(l0_only_model, allow_l0=True, cwd=repo)
    # child model is allowed for child tiers
    org_bus.validate_child_model("synth-child-model", allow_l0=False, cwd=repo)

    rpc_calls: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        rpc_calls.append(payload)
        return {"conversation": {"id": f"cid-m-{len(rpc_calls)}", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    # L1/L2/L3/worker cannot request L0-only models or pass --allow-l0-model
    for lvl in ("L1", "L2", "L3", "worker"):
        for l0_only_model in ("synth-l0-alpha",):
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "org_bus.py", "launch-one",
                    "--slot", f"slot_{lvl.lower()}_{l0_only_model}",
                    "--title", f"{lvl} Test",
                    "--level", lvl,
                    "--model", l0_only_model,
                    "--brief-file", str(brief),
                    "--output-dir", str(out_dir),
                    "--repo-root", str(repo),
                    "--shifts-dir", str(shifts_dir),
                    "--no-gh-issue",
                ],
            )
            with pytest.raises(ValueError, match="forbidden"):
                org_bus.main()

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "org_bus.py", "launch-one",
                "--slot", f"slot_{lvl.lower()}_flag",
                "--title", f"{lvl} Flag Test",
                "--level", lvl,
                "--allow-l0-model",
                "--brief-file", str(brief),
                "--output-dir", str(out_dir),
                "--repo-root", str(repo),
                "--shifts-dir", str(shifts_dir),
                "--no-gh-issue",
            ],
        )
        with pytest.raises(ValueError, match="strictly restricted to L0"):
            org_bus.main()

    # Universal bans rejected everywhere including L0 (with or without --allow-l0-model)
    for bad_model in ("claude-sonnet-4", "anthropic-opus-4", "gemini-flash-lite"):
        for extra_flags in ([], ["--allow-l0-model"]):
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "org_bus.py", "launch-one",
                    "--slot", "l0_bad_model",
                    "--title", "L0 Bad Model",
                    "--level", "L0",
                    "--model", bad_model,
                    *extra_flags,
                    "--brief-file", str(brief),
                    "--output-dir", str(out_dir),
                    "--repo-root", str(repo),
                    "--shifts-dir", str(shifts_dir),
                    "--no-gh-issue",
                ],
            )
            with pytest.raises(ValueError, match="forbidden"):
                org_bus.main()

    assert rpc_calls == []

    # L0 auto-enables allow_l0=True: succeeds WITHOUT --allow-l0-model for L0-allowed models
    for idx, l0_model in enumerate(("synth-l0-alpha",), start=1):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "org_bus.py", "launch-one",
                "--slot", f"l0_auto_{idx}",
                "--title", f"L0 Auto {idx}",
                "--level", "L0",
                "--model", l0_model,
                "--brief-file", str(brief),
                "--output-dir", str(out_dir / f"auto_{idx}"),
                "--repo-root", str(repo),
                "--shifts-dir", str(shifts_dir),
                "--no-gh-issue",
            ],
        )
        assert org_bus.main() == 0
        assert rpc_calls[-1]["model"] == l0_model

    # L0 WITH --allow-l0-model also succeeds
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch-one",
            "--slot", "l0_shift2",
            "--title", "L0 Shift 2",
            "--level", "L0",
            "--model", "synth-l0-alpha",
            "--allow-l0-model",
            "--brief-file", str(brief),
            "--output-dir", str(out_dir / "explicit"),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    assert len(rpc_calls) >= 2
    assert rpc_calls[-1]["model"] == "synth-l0-alpha"

    # Server returning a banned model raises RuntimeError
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: {"conversation": {"id": "cid-bad", "model": "synth-l0-alpha"}},
    )
    with pytest.raises(RuntimeError, match="banned model"):
        org_bus.create_full_conversation(
            project_id="proj-models",
            title="Bad Echo",
            model="synth-child-model",
            tags=[],
            prompt_text="hi",
            cwd=repo,
        )


def test_org_bus_peer_swarm_anti_poaching_and_anti_hogging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "antigravity_project_id": "proj-peer",
            "github": {
                "repo": "acme/demo-app",
                "enforce_issue_binding": True,
                "peer_swarms": [
                    {
                        "name": "Partner Swarm",
                        "owner_label": "owner:partner-swarm",
                        "min_ready_feature_tickets": 2,
                        "relay_issue": 99,
                    }
                ],
            },
        },
    )
    brief = tmp_path / "brief.md"
    brief.write_text("# Peer test\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"

    starved_issues = [
        {"number": 21, "title": "Feature A", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]},
        # Hygiene grunt work MUST NOT count toward feature queue!
        {"number": 22, "title": "Lint cleanup", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}, {"name": "type:hygiene"}]},
        {"number": 23, "title": "Docs typo", "labels": [{"name": "owner:partner-swarm"}, {"name": "documentation"}, {"name": "feature"}]},
        {"number": 30, "title": "Our task", "labels": [{"name": "type:feature"}]},
    ]
    healthy_issues = starved_issues + [
        {"number": 24, "title": "Feature B", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]},
    ]
    issue_state = {"items": starved_issues}

    monkeypatch.setattr(gh_board, "run_gh", lambda args, stdin_text=None: json.dumps(issue_state["items"]))
    rpc_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: (
            {"ok": True}
            if method == "UpdateConversation"
            else (rpc_calls.append(payload) or {"conversation": {"id": f"cid-p-{len(rpc_calls)}", "model": payload["model"]}})
        ),
    )

    def _argv(issue_num: str, extra: list[str] | None = None) -> list[str]:
        return [
            "org_bus.py", "launch-one",
            "--slot", "l2_local",
            "--title", "Local L2",
            "--level", "L2",
            "--epic", "4",
            "--issue", issue_num,
            "--brief-file", str(brief),
            "--output-dir", str(out_dir),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
        ] + (extra or [])

    # 1. Starved peer queue blocks launching even our own ticket #30
    monkeypatch.setattr(sys, "argv", _argv("30"))
    with pytest.raises(ValueError, match="Anti-hogging gate blocked.*1/2.*Relay Issue #99"):
        org_bus.main()
    assert rpc_calls == []

    # 2. Healthy peer queue still blocks poaching peer ticket #21
    issue_state["items"] = healthy_issues
    monkeypatch.setattr(sys, "argv", _argv("21"))
    with pytest.raises(ValueError, match="Refusing to poach peer-swarm ticket #21"):
        org_bus.main()
    assert rpc_calls == []

    # 3. Healthy peer queue allows launching our own ticket #30
    monkeypatch.setattr(sys, "argv", _argv("30"))
    assert org_bus.main() == 0
    assert len(rpc_calls) == 1

    # 4. --allow-peer-takeover explicitly permits reassigned peer ticket #21
    monkeypatch.setattr(sys, "argv", _argv("21", ["--allow-peer-takeover"]))
    assert org_bus.main() == 0
    assert len(rpc_calls) == 2


def test_org_bus_watch_all_any_stale_incomplete_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    monkeypatch.setattr(org_bus, "_has_recent_brain_or_swarm_activity", lambda cid, grace_seconds=900.0: False)
    monkeypatch.setattr(org_bus.time, "sleep", lambda _s: None)

    deliv_a = tmp_path / "a" / "deliverable.md"
    deliv_a.parent.mkdir()
    deliv_a.write_text("# A\nDone.\n", encoding="utf-8")
    done_a = deliv_a.parent / "DONE.json"

    deliv_b = tmp_path / "b" / "deliverable.md"
    deliv_b.parent.mkdir()
    deliv_b.write_text("# B\nDone.\n", encoding="utf-8")
    done_b = deliv_b.parent / "DONE.json"

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {"slot": "slot_a", "conversation_id": "cid-a", "done_sentinel": str(done_a)},
                    {"slot": "slot_b", "conversation_id": "cid-b", "done_sentinel": str(done_b)},
                ]
            }
        ),
        encoding="utf-8",
    )

    # 1. wake-mode=all succeeds when both have matching DONE.json
    done_a.write_text(json.dumps(_valid_done_payload(slot="slot_a", cid="cid-a", deliverable=deliv_a)), encoding="utf-8")
    done_b.write_text(json.dumps(_valid_done_payload(slot="slot_b", cid="cid-b", deliverable=deliv_b)), encoding="utf-8")
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "IDLE")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest), "--wake-mode", "all", "--interval", "0.0", "--max-wait", "5"])
    assert org_bus.main() == 0
    assert "WAKE_ALL_COMPLETE" in capsys.readouterr().out

    # 2. wake-mode=any succeeds when only slot_a is DONE (slot_b has stale DONE.json)
    done_b.write_text(json.dumps(_valid_done_payload(slot="slot_b", cid="cid-OLD", deliverable=deliv_b)), encoding="utf-8")
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "RUNNING")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest), "--wake-mode", "any", "--interval", "0.0", "--max-wait", "5"])
    assert org_bus.main() == 0
    out_any = capsys.readouterr().out
    assert "WAKE_ANY" in out_any
    assert "STALE_DONE" in out_any

    # 3. Timeout cleanly returns exit code 2 when slot_b stays RUNNING with stale DONE.json
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        val = clock["t"]
        clock["t"] += 2.0
        return val

    monkeypatch.setattr(org_bus.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest), "--wake-mode", "all", "--interval", "0.0", "--max-wait", "3.0"])
    assert org_bus.main() == 2
    assert "[TIMEOUT]" in capsys.readouterr().out

    # 4. IDLE_NO_DONE returns exit code 3 after RUNNING -> 3 consecutive IDLE ticks
    done_b.unlink()
    states = {"cid-b": ["RUNNING", "IDLE", "IDLE", "IDLE", "IDLE"]}

    def seq_state(cid: str) -> str:
        if cid == "cid-a":
            return "IDLE"
        seq = states["cid-b"]
        return seq.pop(0) if seq else "IDLE"

    clock["t"] = 0.0
    monkeypatch.setattr(org_bus, "get_conv_state", seq_state)
    monkeypatch.setattr(org_bus.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest), "--wake-mode", "all", "--interval", "0.0", "--max-wait", "60.0"])
    assert org_bus.main() == 3
    assert "WAKE_ALL_INCOMPLETE" in capsys.readouterr().out


def test_org_bus_validate_done_and_handoff_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    out_dir = tmp_path / "shift_out"
    out_dir.mkdir()
    deliv = out_dir / "deliverable.md"
    done_file = out_dir / "DONE.json"

    # Missing deliverable.md rejected
    done_file.write_text(json.dumps(_valid_done_payload(deliverable=deliv)), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 1
    res = json.loads(capsys.readouterr().out)
    assert res["valid"] is False
    assert any("deliverable_missing_or_empty" in e for e in res["errors"])

    # Empty deliverable.md also rejected
    deliv.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 1
    res = json.loads(capsys.readouterr().out)
    assert any("deliverable_missing_or_empty" in e for e in res["errors"])

    # Non-empty deliverable makes unbound DONE.json valid
    deliv.write_text("# Deliverable\nAll checks passed.\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    # Bound pcp_card.json requires gh_issue_updated: true and SHA citation when PR opened
    pcp_engine.mint_shift_card(
        conversation_id="cid-done-1",
        level="L2",
        role="builder",
        slot="l2_demo",
        workspace_root=tmp_path,
        epic_issue="4",
        ticket_issue="12",
        deliverable_path=str(deliv),
        done_sentinel=str(done_file),
        output_card=out_dir / "pcp_card.json",
        strict_index=True,
    )
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 1
    assert any("missing_gh_issue_sync" in e for e in json.loads(capsys.readouterr().out)["errors"])

    done_file.write_text(
        json.dumps(
            _valid_done_payload(
                deliverable=deliv,
                extra={"gh_issue_updated": True, "pr_url": "https://github.com/acme/demo-app/pull/15"},
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 1
    assert any("missing_pr_sha_citation" in e for e in json.loads(capsys.readouterr().out)["errors"])

    done_file.write_text(
        json.dumps(
            _valid_done_payload(
                deliverable=deliv,
                extra={
                    "gh_issue_updated": True,
                    "pr_url": "https://github.com/acme/demo-app/pull/15",
                    "head_sha": "deadbeef1234",
                },
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "done", "--file", str(done_file)])
    assert org_bus.main() == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    # Handoff validation: SHIFT_HANDOFF.json + companion SHIFT_HANDOFF.md
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir()
    hf_md = handoff_dir / "SHIFT_HANDOFF.md"
    hf_md.write_text("# Shift Handoff\nComplete context for next shift.\n", encoding="utf-8")
    hf_json = handoff_dir / "SHIFT_HANDOFF.json"
    hf_json.write_text(json.dumps(_valid_handoff_payload()), encoding="utf-8")
    assert hf_md.is_file() and hf_md.stat().st_size > 0
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "handoff", "--file", str(hf_json)])
    assert org_bus.main() == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    # Invalid handoff: bad trigger_level, empty trigger_reasons, < 3 moves, bad timestamp, missing key
    bad_hf = _valid_handoff_payload()
    del bad_hf["rejected_paths"]
    bad_hf["trigger_level"] = "purple"
    bad_hf["trigger_reasons"] = []
    bad_hf["first_three_moves"] = ["Only one"]
    bad_hf["handoff_utc"] = "not-a-timestamp"
    hf_json.write_text(json.dumps(bad_hf), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "validate", "--kind", "handoff", "--file", str(hf_json)])
    assert org_bus.main() == 1
    errs = json.loads(capsys.readouterr().out)["errors"]
    assert "missing_required_key:rejected_paths" in errs
    assert any(e.startswith("invalid_trigger_level:") for e in errs)
    assert any("trigger_reasons" in e for e in errs)
    assert any("first_three_moves" in e for e in errs)
    assert "invalid_handoff_utc" in errs


def test_org_bus_retire_archives_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": payload["conversationId"],
                    "annotations": {"title": "L2-QA: Tests", "tags": ["l2"]},
                }
            }
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "retire", "--conversation-id", "cid-ret-1", "--archive", "--shifts-dir", str(shifts_dir)],
    )
    assert org_bus.main() == 0

    receipt = json.loads(capsys.readouterr().out)
    assert receipt["retired"] == "cid-ret-1"
    assert receipt["new_title"] == "[SHIFT-ENDED] L2-QA: Tests"
    assert receipt["archived"] is True
    assert receipt["cards_updated"] == []
    assert isinstance(receipt["retired_utc"], str) and receipt["retired_utc"].endswith("Z")
    assert set(receipt.keys()) >= {"retired", "new_title", "archived", "cards_updated", "retired_utc"}
    assert calls[1][0] == "UpdateConversation"
    ann = calls[1][1]["annotations"]
    assert ann["title"] == "[SHIFT-ENDED] L2-QA: Tests"
    assert ann["pinned"] is False
    assert ann["archived"] is True
    assert ann["tags"] == ["l2", "shift-ended"]

    # Calling retire again on already-prefixed/tagged conversation does not duplicate prefix or tag
    calls.clear()
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: (
            calls.append((method, payload))
            or {
                "conversation": {
                    "id": payload["conversationId"],
                    "annotations": {"title": "[SHIFT-ENDED] L2-QA: Tests", "tags": ["l2", "shift-ended"]},
                }
            }
        ),
    )
    # Default retire archives AND unpins (and stays idempotent on prefix/tag)
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "retire", "--conversation-id", "cid-ret-1", "--shifts-dir", str(shifts_dir)],
    )
    assert org_bus.main() == 0
    receipt2 = json.loads(capsys.readouterr().out)
    assert receipt2["new_title"] == "[SHIFT-ENDED] L2-QA: Tests"
    assert receipt2["archived"] is True
    assert calls[1][1]["annotations"]["pinned"] is False
    assert calls[1][1]["annotations"]["archived"] is True
    assert calls[1][1]["annotations"]["tags"] == ["l2", "shift-ended"]

    # Explicit --no-archive keeps archived=False while still unpinning
    calls.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "retire", "--conversation-id", "cid-ret-1", "--no-archive", "--shifts-dir", str(shifts_dir)],
    )
    assert org_bus.main() == 0
    receipt3 = json.loads(capsys.readouterr().out)
    assert receipt3["new_title"] == "[SHIFT-ENDED] L2-QA: Tests"
    assert receipt3["archived"] is False
    assert calls[1][1]["annotations"]["pinned"] is False
    assert calls[1][1]["annotations"]["archived"] is False
    assert calls[1][1]["annotations"]["tags"] == ["l2", "shift-ended"]


# ---------------------------------------------------------------------------
# gh_board.py E2E tests
# ---------------------------------------------------------------------------


def test_gh_board_bootstrap_and_alias_sync_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "github": {
                "repo": "acme/demo-app",
                "labels": {
                    "status": ["status:ready", "status:triage"],
                    "type": ["type:feature", "type:ops"],
                },
                "area_labels": [
                    {"name": "area:runtime", "color": "123456", "description": "Runtime layer"},
                    {"name": "type:bug", "color": "000000", "description": "Duplicate ignored"},
                ],
            }
        },
    )
    monkeypatch.chdir(repo)

    gh_calls: list[list[str]] = []

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        gh_calls.append(args)
        return ""

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    for cmd_name in ("bootstrap", "bootstrap-labels"):
        gh_calls.clear()
        assert gh_board.main([cmd_name]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["repo"] == "acme/demo-app"
        created_names = [call[2] for call in gh_calls if call[:2] == ["label", "create"]]
        assert len(created_names) == out["synced_labels"]
        assert len(created_names) == len({n.lower() for n in created_names})
        assert "status:ready" in created_names
        assert "status:triage" in created_names
        assert "type:ops" in created_names
        assert "area:runtime" in created_names
        assert all("--force" in call for call in gh_calls)


def test_gh_board_create_with_and_without_epic_links_subissue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"github": {"repo": "acme/demo-app"}})
    monkeypatch.chdir(repo)

    gh_calls: list[tuple[list[str], str | None]] = []

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        gh_calls.append((args, stdin_text))
        if args[:2] == ["issue", "list"]:
            return "[]"
        if args[:2] == ["issue", "create"]:
            return "https://github.com/acme/demo-app/issues/42\n"
        if args[:3] == ["issue", "view", "42"]:
            return json.dumps({
                "id": "I_child_42",
                "number": 42,
                "title": "Add E2E tests",
                "labels": [],
                "url": "https://github.com/acme/demo-app/issues/42",
            })
        if args[:3] == ["issue", "view", "4"]:
            return json.dumps({
                "id": "I_epic_4",
                "number": 4,
                "title": "Runtime QA",
                "labels": [{"name": "type:epic"}],
                "url": "https://github.com/acme/demo-app/issues/4",
            })
        if args[:2] == ["api", "graphql"]:
            return json.dumps({"data": {"addSubIssue": {"issue": {"number": 4}, "subIssue": {"number": 42}}}})
        raise AssertionError(f"Unexpected gh call: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    # Create with --epic links native sub-issue via GraphQL addSubIssue
    rc = gh_board.main([
        "create",
        "--title", "Add E2E tests",
        "--body", "Full mocked suite",
        "--milestone", "Wave 1",
        "--label", "type:feature,priority:P1",
        "--label", "level:L2",
        "--epic", "4",
    ])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res == {
        "repo": "acme/demo-app",
        "number": 42,
        "url": "https://github.com/acme/demo-app/issues/42",
        "epic": 4,
    }

    assert gh_calls[0][0][:2] == ["issue", "list"]
    create_args, create_stdin = gh_calls[1]
    assert create_args[:2] == ["issue", "create"]
    assert "--milestone" in create_args and "Wave 1" in create_args
    assert create_args.count("--label") == 3
    assert create_stdin == "Full mocked suite"

    gql_args, gql_stdin = gh_calls[4]
    assert gql_args == ["api", "graphql", "--input", "-"]
    gql_payload = json.loads(gql_stdin or "{}")
    assert "addSubIssue" in gql_payload["query"]
    assert gql_payload["variables"] == {"parentId": "I_epic_4", "childId": "I_child_42"}

    # Create without --epic makes NO GraphQL call
    gh_calls.clear()
    rc2 = gh_board.main(["create", "--title", "Standalone issue", "--body", "No epic"])
    assert rc2 == 0
    assert json.loads(capsys.readouterr().out)["epic"] is None
    assert not any(args[:2] == ["api", "graphql"] for args, _ in gh_calls)


def test_gh_board_link_and_graphql_error_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"github": {"repo": "acme/demo-app"}})
    monkeypatch.chdir(repo)

    gql_response = {"value": json.dumps({"data": {"addSubIssue": {"issue": {"number": 4}, "subIssue": {"number": 12}}}})}

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[:3] == ["issue", "view", "4"]:
            return json.dumps({"id": "I_epic_4", "number": 4, "title": "Epic", "labels": [], "url": "u4"})
        if args[:3] == ["issue", "view", "12"]:
            return json.dumps({"id": "I_child_12", "number": 12, "title": "Child", "labels": [], "url": "u12"})
        if args[:2] == ["api", "graphql"]:
            payload = json.loads(stdin_text or "{}")
            assert payload["variables"] == {"parentId": "I_epic_4", "childId": "I_child_12"}
            return gql_response["value"]
        raise AssertionError(f"Unexpected gh call: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    # Normal link succeeds
    assert gh_board.main(["link", "--epic", "4", "--issue", "12"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "repo": "acme/demo-app",
        "epic": 4,
        "sub_issue": 12,
        "linked": True,
    }

    # Idempotent "already has a parent" error is tolerated
    gql_response["value"] = json.dumps({"errors": [{"message": "Sub issue already has a parent"}]})
    assert gh_board.main(["link", "--epic", "4", "--issue", "12"]) == 0
    assert json.loads(capsys.readouterr().out)["linked"] is True

    # Real GraphQL error raises RuntimeError
    gql_response["value"] = json.dumps({"errors": [{"message": "Permission denied"}]})
    with pytest.raises(RuntimeError, match="Permission denied"):
        gh_board.main(["link", "--epic", "4", "--issue", "12"])


def test_gh_board_transition_comment_and_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"github": {"repo": "acme/demo-app"}})
    monkeypatch.chdir(repo)

    gh_calls: list[tuple[list[str], str | None]] = []
    cur_labels = {"value": [{"name": "type:feature"}, {"name": "status:ready"}, {"name": "status:blocked"}]}

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        gh_calls.append((args, stdin_text))
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_12",
                "number": 12,
                "title": "Issue 12",
                "labels": cur_labels["value"],
                "url": "https://github.com/acme/demo-app/issues/12",
            })
        return ""

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    # Transition swaps status:* labels and posts comment
    assert gh_board.main(["transition", "--issue", "12", "--status", "in-review", "--comment", "PR #15 ready"]) == 0
    tr_out = json.loads(capsys.readouterr().out)
    assert tr_out["added"] == "status:in-review"
    assert sorted(tr_out["removed"]) == ["status:blocked", "status:ready"]
    edit_args = gh_calls[1][0]
    assert edit_args[:4] == ["issue", "edit", "12", "-R"]
    assert "--add-label" in edit_args and "status:in-review" in edit_args
    assert edit_args.count("--remove-label") == 2
    assert gh_calls[2] == (["issue", "comment", "12", "-R", "acme/demo-app", "--body-file", "-"], "PR #15 ready")

    # Transition without --comment omits issue comment call
    gh_calls.clear()
    cur_labels["value"] = [{"name": "status:in-review"}]
    assert gh_board.main(["transition", "--issue", "12", "--status", "blocked"]) == 0
    assert json.loads(capsys.readouterr().out)["added"] == "status:blocked"
    assert not any(args[:2] == ["issue", "comment"] for args, _ in gh_calls)

    # Invalid status rejected
    with pytest.raises(ValueError, match="Invalid status"):
        gh_board.main(["transition", "--issue", "12", "--status", "nonexistent"])

    # Comment subcommand rejects empty body, posts non-empty body
    with pytest.raises(ValueError, match="empty"):
        gh_board.main(["comment", "--issue", "12", "--body", "   "])
    gh_calls.clear()
    assert gh_board.main(["comment", "--issue", "12", "--body", "Verified locally"]) == 0
    assert json.loads(capsys.readouterr().out)["commented"] is True
    assert gh_calls[0] == (["issue", "comment", "12", "-R", "acme/demo-app", "--body-file", "-"], "Verified locally")

    # Close strips status:* labels, posts receipt comment, and closes issue
    gh_calls.clear()
    cur_labels["value"] = [{"name": "type:feature"}, {"name": "status:in-review"}]
    assert gh_board.main(["close", "--issue", "12", "--comment", "Merged in #15 (deadbeef)"]) == 0
    cl_out = json.loads(capsys.readouterr().out)
    assert cl_out == {"repo": "acme/demo-app", "issue": 12, "closed": True, "removed": ["status:in-review"]}
    assert gh_calls[1][0][:3] == ["issue", "edit", "12"]
    assert "--remove-label" in gh_calls[1][0] and "status:in-review" in gh_calls[1][0]
    assert gh_calls[2] == (["issue", "comment", "12", "-R", "acme/demo-app", "--body-file", "-"], "Merged in #15 (deadbeef)")
    assert gh_calls[3][0] == ["issue", "close", "12", "-R", "acme/demo-app"]

    # Close skips issue edit when no status:* labels exist
    gh_calls.clear()
    cur_labels["value"] = [{"name": "type:feature"}]
    assert gh_board.main(["close", "--issue", "12", "--comment", "Done", "--allow-no-evidence"]) == 0
    assert not any(args[:2] == ["issue", "edit"] for args, _ in gh_calls)


def test_gh_board_board_markdown_and_json_formats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "github": {
                "repo": "acme/demo-app",
                "peer_swarms": [
                    {
                        "name": "Partner Swarm",
                        "owner_label": "owner:partner-swarm",
                        "min_ready_feature_tickets": 2,
                        "relay_issue": 99,
                    }
                ],
            }
        },
    )
    monkeypatch.chdir(repo)

    sample_issues = [
        {"number": 4, "title": "Runtime QA Epic", "labels": [{"name": "type:epic"}], "milestone": {"title": "Wave 1"}, "url": "u4"},
        {"number": 5, "title": "Choose cache TTL", "labels": [{"name": "type:decision"}], "milestone": None, "url": "u5"},
        {"number": 12, "title": "E2E Tests", "labels": [{"name": "status:in-review"}, {"name": "type:feature"}], "milestone": {"title": "Wave 1"}, "url": "u12"},
        {"number": 21, "title": "Partner Feature", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}], "milestone": None, "url": "u21"},
        {"number": 30, "title": "GPU Bench", "labels": [{"name": "status:blocked-compute"}], "milestone": None, "url": "u30"},
    ]
    monkeypatch.setattr(gh_board, "run_gh", lambda args, stdin_text=None: json.dumps(sample_issues))

    # Markdown output (default)
    assert gh_board.main(["board"]) == 0
    md = capsys.readouterr().out
    assert "# GitHub Swarm Board — `acme/demo-app` (`5` Open)" in md
    assert "[ANTI-HOGGING GATE FAILED]" in md
    assert "Relay Issue #99" in md
    assert "- #4 Runtime QA Epic (`Wave 1`)" in md
    assert "- #5 Choose cache TTL" in md
    assert "- #12 E2E Tests (`Wave 1`)" in md
    assert "- #21 Partner Feature [owner:partner-swarm]" in md
    assert "- #30 GPU Bench" in md

    # JSON output
    assert gh_board.main(["board", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["repo"] == "acme/demo-app"
    assert data["open_count"] == 5
    assert len(data["issues"]) == 5
    assert data["peer_swarms"][0]["feature_count"] == 1
    assert data["peer_swarms"][0]["healthy"] is False


def test_gh_board_resolve_repo_fallback_to_gh_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    monkeypatch.setattr(gh_board, "run_gh", lambda args, stdin_text=None: json.dumps({"nameWithOwner": "acme/from-gh"}))
    assert gh_board.resolve_repo("", cwd=empty_repo) == "acme/from-gh"
    assert gh_board.resolve_repo("acme/explicit", cwd=empty_repo) == "acme/explicit"


# ---------------------------------------------------------------------------
# Wave 6B (Issue #84): L3, L4 Reject, status --tree, DONE telemetry,
# worktree central shift-card indexing, bi-temporal graveyard, launch --parent-cid
# ---------------------------------------------------------------------------


def test_org_bus_launch_one_l3_inheritance_and_l4_reject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(
        repo,
        {
            "antigravity_project_id": "proj-l3-launch",
            "github": {"repo": "acme/demo-app", "enforce_issue_binding": True},
        },
    )
    brief = tmp_path / "brief.md"
    brief.write_text("# L3 Leaf\nExecute scoped check.\n", encoding="utf-8")
    out_dir = tmp_path / "out_l3"
    shifts_dir = tmp_path / "shifts"
    calls: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        calls.append(payload)
        return {"conversation": {"id": f"cid-l3-{len(calls)}", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    base = [
        "org_bus.py", "launch-one",
        "--slot", "l3_leaf",
        "--title", "L3 Leaf Builder",
        "--brief-file", str(brief),
        "--output-dir", str(out_dir),
        "--repo-root", str(repo),
        "--shifts-dir", str(shifts_dir),
    ]

    # L4 rejected before RPC
    monkeypatch.setattr(sys, "argv", base + ["--level", "L4", "--no-gh-issue"])
    with pytest.raises(ValueError, match="caps depth at L3"):
        org_bus.main()
    assert calls == []

    # L3 without --issue or --parent-issue rejected before RPC with structured BusUserError (exit 2)
    monkeypatch.setattr(sys, "argv", base + ["--level", "L3", "--epic", "83"])
    assert org_bus.main() == 2
    assert calls == []
    err = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error_type"] == "BusUserError"
    assert "missing --issue or --parent-issue" in err["error"]

    # L3 with --parent-issue inherits parent Epic without setting no_gh_issue=True
    monkeypatch.setattr(
        sys,
        "argv",
        base + ["--level", "L3", "--role", "builder", "--parent-issue", "83", "--parent-cid", "cid-l2-p", "--auto-role-layer"],
    )
    assert org_bus.main() == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["pcp_level"] == "L3"
    assert rec["effective_model_arg"]
    org_bus.validate_child_model(rec["effective_model_arg"], cwd=repo)
    assert rec.get("no_gh_issue") is None
    card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
    assert card["level"] == "L3"
    assert card["parent_issue"] == "83"
    assert card.get("no_gh_issue") is None
    idx_card = json.loads((shifts_dir / "cid-l3-1.json").read_text(encoding="utf-8"))
    assert idx_card["level"] == "L3"

    # L3 with --issue only also succeeds
    monkeypatch.setattr(sys, "argv", base + ["--level", "L3", "--issue", "84"])
    assert org_bus.main() == 0
    assert len(calls) == 2


def test_org_bus_launch_manifest_parent_cid_and_l4_reject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-m-pcid"})
    brief = tmp_path / "brief.md"
    brief.write_text("# Task\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "no_gh_issue": True,
                "parent_conversation_id": "cid-manifest-default",
                "conversations": [
                    {
                        "slot": "l3_inherit",
                        "title": "L3 Inherit",
                        "level": "L3",
                        "brief_path": str(brief),
                        "output_dir": str(tmp_path / "out1"),
                    },
                    {
                        "slot": "l3_explicit",
                        "title": "L3 Explicit",
                        "level": "L3",
                        "parent_conversation_id": "cid-entry-explicit",
                        "brief_path": str(brief),
                        "output_dir": str(tmp_path / "out2"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    calls: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        calls.append(payload)
        return {"conversation": {"id": f"cid-mc-{len(calls)}", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    from datetime import datetime, timedelta, timezone
    from fractalpus.planner_council.contract import default_contract_path, seal_plan_contract

    _contract = seal_plan_contract(
        work_id="manifest",
        repo="josh-p-dev/Fractalpus",
        base_sha="91ede645",
        owned_globs=["src/l3_inherit.py", "src/l3_explicit.py"],
        intent="test org_bus launch manifest parent cid inheritance and l4 rejection",
        alternatives_rejected=["skip"],
        invariants=["parent cid precedence and l4 fail-closed"],
        verification=["pytest"],
        consumer_wiring_proof={
            "producer_paths": ["scripts/org_bus.py"],
            "runtime_callers": ["org_bus.main"],
            "autonomic_trigger": "bus launch",
        },
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    _cpath = default_contract_path(repo, "manifest")
    _cpath.parent.mkdir(parents=True, exist_ok=True)
    _cpath.write_text(json.dumps(_contract.to_dict()), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch",
            "--manifest", str(manifest_path),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--parent-cid", "cid-cli-override",
        ],
    )
    assert org_bus.main() == 0
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_slot = {c["slot"]: c for c in updated["conversations"]}
    assert by_slot["l3_inherit"]["parent_conversation_id"] == "cid-cli-override"
    assert by_slot["l3_explicit"]["parent_conversation_id"] == "cid-entry-explicit"
    assert json.loads((shifts_dir / f"{by_slot['l3_inherit']['conversation_id']}.json").read_text(encoding="utf-8"))["parent_conversation_id"] == "cid-cli-override"
    assert json.loads((shifts_dir / f"{by_slot['l3_explicit']['conversation_id']}.json").read_text(encoding="utf-8"))["parent_conversation_id"] == "cid-entry-explicit"

    # L4 manifest entry fails closed before RPC
    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text(
        json.dumps(
            {
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l4_illegal",
                        "title": "Illegal L4",
                        "level": "L4",
                        "brief_path": str(brief),
                        "output_dir": str(tmp_path / "out_bad"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    calls.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "launch", "--manifest", str(bad_manifest), "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    with pytest.raises(ValueError, match="caps depth at L3"):
        org_bus.main()
    assert calls == []


def test_org_bus_rotate_shift_l3_and_reject_l4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-rot"})
    hf_out = tmp_path / "handoff"
    monkeypatch.setattr(
        org_bus,
        "collect_live_shift_snapshot",
        lambda **kwargs: {
            "collected_utc": "2026-12-18T20:00:00Z",
            "repo_root": str(repo),
            "ops_dir": str(tmp_path / "ops"),
            "git_head": "1e2c638",
            "git_status": "## feat/test",
            "worktrees": [],
            "open_prs": [],
            "open_issues": [],
            "children": [],
        },
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "rotate-shift",
            "--shift-id", "l3-shift-1",
            "--role-level", "L3",
            "--repo-root", str(repo),
            "--handoff-out", str(hf_out),
            "--no-retire",
        ],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["handoff_valid"] is True
    hf_data = json.loads((hf_out / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert hf_data["role_level"] == "L3"

    # CLI rejects L4
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "rotate-shift", "--shift-id", "l4-bad", "--role-level", "L4", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exc_info:
        org_bus.main()
    assert exc_info.value.code == 2

    # Direct cmd_rotate_shift call raises ValueError on L4
    ns = types.SimpleNamespace(
        shift_id="l4-bad",
        role_level="L4",
        conversation_id="",
        parent_cid="",
        trigger_level="yellow",
        trigger_reason=[],
        intent="",
        next_move=[],
        manifest="",
        repo_root=str(repo),
        ops_dir="",
        current_md="",
        handoff_out=str(hf_out),
        no_retire=True,
        dry_run=True,
        archive=False,
        artifact_dir="",
    )
    with pytest.raises(ValueError, match="caps depth at L3"):
        org_bus.cmd_rotate_shift(ns)


def test_org_bus_status_tree_and_flat_backward_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# Done\n", encoding="utf-8")
    done_l3 = tmp_path / "DONE_l3.json"
    done_l3.write_text(json.dumps(_valid_done_payload(slot="l3_leaf", cid="cid-l3", deliverable=deliv)), encoding="utf-8")

    # Manifest holds L0 -> L1 -> L2; L3 is discovered from shifts_dir!
    # Unrelated orphan card in shifts_dir must NOT pollute the tree.
    (shifts_dir / "cid-l3.json").write_text(
        json.dumps({
            "conversation_id": "cid-l3",
            "slot": "l3_leaf",
            "level": "L3",
            "role": "builder",
            "parent_conversation_id": "cid-l2",
            "done_sentinel": str(done_l3),
        }),
        encoding="utf-8",
    )
    (shifts_dir / "cid-unrelated.json").write_text(
        json.dumps({
            "conversation_id": "cid-unrelated",
            "slot": "other_wave",
            "level": "L1",
            "role": "coordinator",
            "parent_conversation_id": "cid-other-root",
        }),
        encoding="utf-8",
    )

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({
            "conversations": [
                {"slot": "l0_root", "conversation_id": "cid-l0", "level": "L0", "role": "coordinator"},
                {"slot": "l1_lead", "conversation_id": "cid-l1", "level": "L1", "role": "coordinator", "parent_conversation_id": "cid-l0"},
                {"slot": "l2_b", "conversation_id": "cid-l2", "level": "L2", "role": "builder", "parent_conversation_id": "cid-l1"},
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "RUNNING")

    # 1. Default status (NO --tree) returns exact flat JSON array
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(manifest)])
    assert org_bus.main() == 0
    flat = json.loads(capsys.readouterr().out)
    assert isinstance(flat, list)
    assert [r["slot"] for r in flat] == ["l0_root", "l1_lead", "l2_b"]

    # 2. status --tree builds full L0 -> L1 -> L2 -> L3 tree
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(manifest), "--tree", "--json", "--shifts-dir", str(shifts_dir)])
    assert org_bus.main() == 0
    tree = json.loads(capsys.readouterr().out)
    assert tree["max_depth"] == 3
    assert tree["total_nodes"] == 4
    assert len(tree["roots"]) == 1
    l0 = tree["roots"][0]
    assert l0["conversation_id"] == "cid-l0" and l0["depth"] == 0
    l1 = l0["children"][0]
    assert l1["conversation_id"] == "cid-l1" and l1["depth"] == 1
    l2 = l1["children"][0]
    assert l2["conversation_id"] == "cid-l2" and l2["depth"] == 2
    l3 = l2["children"][0]
    assert l3["conversation_id"] == "cid-l3" and l3["depth"] == 3 and l3["level"] == "L3" and l3["status"] == "DONE"

    # 3. Cycle safety: pure 2-node cycle terminates cleanly
    cycle_manifest = tmp_path / "cycle.json"
    cycle_manifest.write_text(
        json.dumps({
            "conversations": [
                {"slot": "a", "conversation_id": "cid-a", "parent_conversation_id": "cid-b"},
                {"slot": "b", "conversation_id": "cid-b", "parent_conversation_id": "cid-a"},
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(cycle_manifest), "--tree", "--json", "--shifts-dir", str(tmp_path / "empty_shifts")])
    assert org_bus.main() == 0
    cyc = json.loads(capsys.readouterr().out)
    assert cyc["total_nodes"] == 2


def test_org_bus_validate_done_l3_telemetry_fields(tmp_path: Path) -> None:
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
    done_file = tmp_path / "DONE.json"

    # Valid DONE with all optional L3 fields across every valid delegation_mode
    for mode in ("direct_sniper", "mode_a", "mode_b", "hybrid", "none"):
        done_file.write_text(
            json.dumps(
                _valid_done_payload(
                    deliverable=deliv,
                    extra={
                        "l3_children_count": 2,
                        "l3_subagents_count": 0,
                        "independent_verifier_used": True,
                        "delegation_mode": mode,
                    },
                )
            ),
            encoding="utf-8",
        )
        assert org_bus.validate_json_packet(done_file, "done") == []

    # Invalid cases rejected
    bad_cases = [
        ({"l3_children_count": True}, "invalid_l3_children_count"),
        ({"l3_children_count": -1}, "invalid_l3_children_count"),
        ({"l3_subagents_count": 1.5}, "invalid_l3_subagents_count"),
        ({"l3_subagents_count": "2"}, "invalid_l3_subagents_count"),
        ({"independent_verifier_used": "true"}, "invalid_independent_verifier_used"),
        ({"independent_verifier_used": 1}, "invalid_independent_verifier_used"),
        ({"delegation_mode": ""}, "invalid_delegation_mode"),
        ({"delegation_mode": "chaos"}, "invalid_delegation_mode"),
    ]
    for extra, expected_err in bad_cases:
        done_file.write_text(json.dumps(_valid_done_payload(deliverable=deliv, extra=extra)), encoding="utf-8")
        errs = org_bus.validate_json_packet(done_file, "done")
        assert any(expected_err in e for e in errs), f"Expected {expected_err} for {extra}, got {errs}"


def test_org_bus_worktree_central_shift_card_indexing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    _clear_org_env(monkeypatch)
    primary = tmp_path / "primary_repo"
    primary.mkdir()
    wt = tmp_path / "wt_feature"

    subprocess.run(["git", "-C", str(primary), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(primary), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(primary), "config", "user.name", "Test"], check=True, capture_output=True)
    (primary / "README.md").write_text("# Primary\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(primary), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(primary), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-b", "feat/wt", str(wt)], check=True, capture_output=True)

    central_ops = tmp_path / "central_ops"
    _write_repo_config(
        primary,
        {
            "antigravity_project_id": "proj-wt",
            "paths": {"ops_runtime_dir": str(central_ops)},
        },
    )
    # Worktree does NOT have central_ops configured locally
    _write_repo_config(wt, {"antigravity_project_id": "proj-wt"})

    brief = tmp_path / "brief.md"
    brief.write_text("# Worktree Task\n", encoding="utf-8")
    out_dir = tmp_path / "out_wt"

    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: (
            {"ok": True}
            if method == "UpdateConversation"
            else {"conversation": {"id": "cid-wt-1", "model": payload["model"]}}
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch-one",
            "--slot", "l3_wt",
            "--title", "L3 Worktree Task",
            "--level", "L3",
            "--brief-file", str(brief),
            "--output-dir", str(out_dir),
            "--repo-root", str(wt),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    rec = json.loads(capsys.readouterr().out)
    central_card = (central_ops / "shifts" / "cid-wt-1.json").resolve()
    assert central_card.is_file(), f"Expected central shift card at {central_card}, got {rec['pcp_card_indices']}"
    assert (out_dir / "pcp_card.json").is_file()
    indexed_resolved = {str(Path(p).resolve()) for p in rec["pcp_card_indices"]}
    assert str(central_card) in indexed_resolved
    assert json.loads(central_card.read_text(encoding="utf-8"))["level"] == "L3"


def test_org_bus_bi_temporal_graveyard_blackboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    bb_dir = tmp_path / "bb"

    # 1. Missing receipt rejected for receipt_verified / --strict-schema
    with pytest.raises(ValueError, match="falsifying_receipt"):
        org_bus.blackboard_post(
            scope="wave6",
            kind="graveyard",
            message="No receipt attempt",
            payload={"hypothesis": "Skip locks"},
            trust_tier="receipt_verified",
            blackboard_dir=str(bb_dir),
        )
    with pytest.raises(ValueError, match="falsifying_receipt"):
        org_bus.blackboard_post(
            scope="wave6",
            kind="graveyard",
            message="Strict missing receipt",
            payload={"hypothesis": "Skip locks"},
            strict_schema=True,
            blackboard_dir=str(bb_dir),
        )

    # 2. Verified graveyard entry auto-populates bi-temporal & provenance fields without mutating payload
    orig_payload = {
        "hypothesis_tested": "Cache TTL 0",
        "falsifying_receipt": "pytest exit=1: stale read",
        "boundary_conditions": "Windows NTFS",
        "do_instead": "Use atomic replace",
    }
    e1 = org_bus.blackboard_post(
        scope="wave6",
        kind="graveyard",
        message="TTL 0 failed",
        payload=orig_payload,
        strict_schema=True,
        blackboard_dir=str(bb_dir),
    )
    assert e1["payload"] == orig_payload
    assert e1["valid_from"]
    assert e1["invalid_at"] is None
    assert e1["superseded_by"] is None
    assert e1["trust_tier"] == "receipt_verified"
    assert e1["receipt_verified"] is True

    # 3. Unverified note allowed when explicitly marked, excluded from --for-injection
    e_unv = org_bus.blackboard_post(
        scope="wave6",
        kind="graveyard",
        message="Rumor only",
        payload={"hypothesis": "Maybe flaky"},
        trust_tier="unverified_note",
        blackboard_dir=str(bb_dir),
    )
    assert e_unv["trust_tier"] == "unverified_note"
    assert e_unv["receipt_verified"] is False

    # 4. Supersede closes e1 in-place without deleting it
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "board-post",
            "--scope", "wave6",
            "--kind", "graveyard",
            "--message", "TTL 0 updated receipt",
            "--payload-json", json.dumps({"hypothesis_tested": "Cache TTL 0 v2", "falsifying_receipt": "exit=2"}),
            "--supersedes", e1["id"],
            "--blackboard-dir", str(bb_dir),
        ],
    )
    assert org_bus.main() == 0
    e2 = json.loads(capsys.readouterr().out)
    assert e2["supersedes"] == e1["id"]

    # File count is still 3 (closed in-place, NEVER deleted)
    scope_files = list((bb_dir / "wave6").glob("*.json"))
    assert len(scope_files) == 3

    # Default read excludes bi-temporally closed e1; include_superseded=True includes all 3
    default_entries = org_bus.blackboard_read(scope="wave6", kind="graveyard", blackboard_dir=str(bb_dir))
    assert [x["id"] for x in default_entries] == [e_unv["id"], e2["id"]]

    all_entries = org_bus.blackboard_read(
        scope="wave6", kind="graveyard", include_superseded=True, blackboard_dir=str(bb_dir),
    )
    by_id = {x["id"]: x for x in all_entries}
    assert {e1["id"], e_unv["id"], e2["id"]}.issubset(by_id)
    assert by_id[e1["id"]]["status"] == "superseded"
    assert by_id[e1["id"]]["superseded_by"] == e2["id"]
    assert by_id[e1["id"]]["invalid_at"] is not None

    # --for-injection strictly excludes BOTH unverified_note AND superseded entries
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "board-read", "--scope", "wave6", "--kind", "graveyard", "--for-injection", "--blackboard-dir", str(bb_dir)],
    )
    assert org_bus.main() == 0
    inj = json.loads(capsys.readouterr().out)
    assert [x["id"] for x in inj] == [e2["id"]]


# ---------------------------------------------------------------------------
# Issue #120 + Shift 5 dogfood: owned_globs validation, apply-plan
# --check-disjoint preflight, Parent Epic body tagging & audit native parent links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("scripts/gh_board.py", "scripts/gh_board.py"),
        (r"scripts\gh_board.py", "scripts/gh_board.py"),
        ("./scripts/./gh_board.py", "scripts/gh_board.py"),
        ("scripts//sub///a.py", "scripts/sub/a.py"),
        ("scripts/", "scripts"),
        ("  scripts/foo/*.py  ", "scripts/foo/*.py"),
    ],
)
def test_gh_board_normalize_owned_glob_valid(raw: str, expected: str) -> None:
    assert gh_board.normalize_owned_glob(raw) == expected


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "",
        "   ",
        ".",
        "./",
        "/",
        "/etc/passwd",
        r"C:\Fractalpus\scripts\gh_board.py",
        "C:/repo/a.py",
        "../secret.py",
        "scripts/../tests/a.py",
        123,
        None,
    ],
)
def test_gh_board_normalize_owned_glob_rejects_invalid(bad_pattern: Any) -> None:
    with pytest.raises(ValueError):
        gh_board.normalize_owned_glob(bad_pattern)


@pytest.mark.parametrize(
    ("pat_a", "pat_b"),
    [
        ("scripts/gh_board.py", "scripts/gh_board.py"),
        (r"scripts\gh_board.py", "scripts/gh_board.py"),
        ("scripts/GH_Board.py", "scripts/gh_board.py"),
        ("scripts/*.py", "scripts/gh_board.py"),
        ("scripts/**", "scripts/sub/a.py"),
        ("scripts/**/a.py", "scripts/a.py"),
        ("scripts/**/a.py", "scripts/sub/deep/a.py"),
        ("scripts/**.py", "scripts/sub/a.py"),
        ("scripts/a?.py", "scripts/a1.py"),
        ("scripts", "scripts/sub/a.py"),
        ("scripts/", "scripts/sub/a.py"),
        ("scripts/*", "scripts/sub/a.py"),
        ("scripts/**/sub", "scripts/x/sub/a.py"),
        ("a", "a/**"),
        ("scripts/*a*.py", "scripts/*b*.py"),
    ],
)
def test_gh_board_globs_may_overlap_true(pat_a: str, pat_b: str) -> None:
    assert gh_board.globs_may_overlap(pat_a, pat_b) is True
    assert gh_board.globs_may_overlap(pat_b, pat_a) is True


@pytest.mark.parametrize(
    ("pat_a", "pat_b"),
    [
        ("scripts/a.py", "scripts/b.py"),
        ("scripts/*.py", "scripts/sub/a.py"),
        ("docs/**", "scripts/**"),
        ("scripts/sub", "scripts/sub_other/a.py"),
        ("scripts/a?.py", "scripts/a12.py"),
        ("scripts/a?.py", "scripts/b1.py"),
        ("scripts/**/a.py", "scripts/sub/deep/b.py"),
        ("scripts/**.py", "scripts/sub/a.md"),
        ("scripts/test_*.py", "scripts/gh_*.py"),
        ("scripts/*.py", "scripts/*.md"),
    ],
)
def test_gh_board_globs_may_overlap_false(pat_a: str, pat_b: str) -> None:
    assert gh_board.globs_may_overlap(pat_a, pat_b) is False
    assert gh_board.globs_may_overlap(pat_b, pat_a) is False


def test_gh_board_validate_wave_plan_owned_globs() -> None:
    valid_plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Epic 1",
                "owned_globs": ["scripts/gh_board.py", r"tests\test_a.py"],
                "sub_issues": [
                    {"key": "s1", "title": "Sub 1", "owned_globs": ["scripts/gh_board.py"]},
                    {"key": "s2", "title": "Sub 2", "owned_globs": []},
                ],
            }
        ],
        "standalone_issues": [
            {"key": "i1", "title": "Standalone", "owned_globs": ["docs/*.md"]},
        ],
    }
    assert gh_board.validate_wave_plan(valid_plan) == []

    invalid_cases = [
        ("scripts/a.py", "owned_globs"),
        (123, "owned_globs"),
        ({}, "owned_globs"),
        ([""], "non-empty string"),
        (["   "], "non-empty string"),
        ([123], "non-empty string"),
        ([None], "non-empty string"),
        (["/etc/passwd"], "relative"),
        ([r"C:\foo\bar.py"], "relative"),
        (["../secret"], "traversal"),
    ]
    for bad_globs, match_text in invalid_cases:
        ep_plan = {"epics": [{"key": "ep1", "title": "Epic 1", "owned_globs": bad_globs}]}
        ep_errs = gh_board.validate_wave_plan(ep_plan)
        assert ep_errs and any(match_text in e for e in ep_errs), f"Epic {bad_globs!r}: {ep_errs}"

        sub_plan = {
            "epics": [
                {
                    "key": "ep1",
                    "title": "Epic 1",
                    "sub_issues": [{"key": "s1", "title": "Sub 1", "owned_globs": bad_globs}],
                }
            ]
        }
        sub_errs = gh_board.validate_wave_plan(sub_plan)
        assert sub_errs and any(match_text in e for e in sub_errs), f"Sub {bad_globs!r}: {sub_errs}"


def test_gh_board_find_epic_glob_overlaps_and_check_disjoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    overlapping_plan = {
        "epics": [
            {
                "key": "ep_a",
                "title": "Board Disjointness",
                "owned_globs": ["scripts/*.py"],
            },
            {
                "key": "ep_b",
                "title": "Merge Train",
                "owned_globs": ["docs/**"],
                "sub_issues": [
                    {"key": "s_b1", "title": "Touch gh_board", "owned_globs": [r"scripts\gh_board.py"]},
                ],
            },
        ]
    }
    overlaps = gh_board.find_epic_glob_overlaps(overlapping_plan)
    assert overlaps == [
        {
            "epic_a": "ep_a",
            "epic_a_title": "Board Disjointness",
            "glob_a": "scripts/*.py",
            "epic_b": "ep_b",
            "epic_b_title": "Merge Train",
            "glob_b": "scripts/gh_board.py",
        }
    ]

    gh_calls: list[list[str]] = []
    gql_calls: list[tuple[str, dict[str, Any]]] = []

    def _fail_if_called(args: list[str], stdin_text: str | None = None) -> str:
        gh_calls.append(list(args))
        raise AssertionError(f"Should not call gh when --check-disjoint fails: {args}")

    def _fail_if_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        gql_calls.append((query, variables or {}))
        raise AssertionError("Should not call GraphQL when --check-disjoint fails")

    with pytest.raises(ValueError, match="ep_a.*Board Disjointness.*scripts/\\*\\.py.*ep_b.*Merge Train.*scripts/gh_board\\.py"):
        gh_board.apply_wave_plan(
            overlapping_plan,
            repo="acme/demo",
            check_disjoint=True,
            preflight_labels=True,
            runner=_fail_if_called,
            gql=_fail_if_gql,
        )
    assert gh_calls == []
    assert gql_calls == []

    # CLI apply-plan --check-disjoint returns exit code 1 with diagnostic on stderr and zero gh calls
    monkeypatch.setattr(gh_board, "run_gh", _fail_if_called)
    plan_file = tmp_path / "overlap_plan.json"
    plan_file.write_text(json.dumps(overlapping_plan), encoding="utf-8")
    rc = gh_board.main(["apply-plan", "--file", str(plan_file), "--repo", "acme/demo", "--check-disjoint"])
    assert rc == 1
    err_out = capsys.readouterr().err
    assert "ep_a" in err_out and "ep_b" in err_out
    assert "Board Disjointness" in err_out and "Merge Train" in err_out
    assert "scripts/*.py" in err_out and "scripts/gh_board.py" in err_out
    assert gh_calls == []

    # Disjoint sibling epics pass check_disjoint cleanly in dry-run mode
    disjoint_plan = {
        "epics": [
            {"key": "ep_a", "title": "Board Work", "owned_globs": ["scripts/gh_board.py"]},
            {"key": "ep_b", "title": "Docs Work", "owned_globs": ["docs/**"]},
        ]
    }
    res = gh_board.apply_wave_plan(
        disjoint_plan,
        repo="acme/demo",
        dry_run=True,
        check_disjoint=True,
        runner=_fail_if_called,
        gql=_fail_if_gql,
    )
    assert res["dry_run"] is True
    disjoint_file = tmp_path / "disjoint_plan.json"
    disjoint_file.write_text(json.dumps(disjoint_plan), encoding="utf-8")
    rc_ok = gh_board.main(["apply-plan", "--file", str(disjoint_file), "--repo", "acme/demo", "--dry-run", "--check-disjoint"])
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True


def test_gh_board_ensure_parent_epic_body_and_apply_plan_tagging() -> None:
    assert gh_board.ensure_parent_epic_body("", 118) == "Parent Epic: #118\n"
    assert gh_board.ensure_parent_epic_body("Task details.", 118) == "Parent Epic: #118\n\nTask details."
    assert gh_board.ensure_parent_epic_body("Parent Epic: #118\n\nDetails", 118) == "Parent Epic: #118\n\nDetails"
    assert gh_board.ensure_parent_epic_body("Already part of #118.", 118) == "Already part of #118."
    assert gh_board.ensure_parent_epic_body("Tracked under epic #118", 118) == "Tracked under epic #118"
    # Reference to a different epic should still tag the actual parent epic.
    assert gh_board.ensure_parent_epic_body("Follow-up to Epic #99", 118).startswith("Parent Epic: #118\n\n")

    plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Wave 7E Epic",
                "body": "Epic body",
                "sub_issues": [
                    {"key": "s_empty", "title": "Empty body sub", "body": ""},
                    {"key": "s_plain", "title": "Plain body sub", "body": "Do the thing."},
                    {"key": "s_has_ref", "title": "Already tagged", "body": "Parent Epic: #118\n\nExisting."},
                    {"key": "s_existing", "title": "Reused issue", "existing_issue": 125},
                ],
            }
        ]
    }
    created_bodies: dict[str, str] = {}
    next_num = {"value": 118}
    linked_pairs: list[tuple[str, str]] = []

    def _fake_runner(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["issue", "create"]:
            title = args[args.index("--title") + 1]
            num = next_num["value"]
            next_num["value"] += 1
            created_bodies[title] = stdin_text or ""
            return f"https://github.com/acme/demo/issues/{num}\n"
        if args[:2] == ["issue", "view"]:
            num = int(args[2])
            return json.dumps({
                "id": f"I_{num}",
                "number": num,
                "title": f"Issue {num}",
                "labels": [],
                "url": f"https://github.com/acme/demo/issues/{num}",
            })
        raise AssertionError(f"Unexpected gh command: {args}")

    def _fake_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        assert "addSubIssue" in query
        assert variables is not None
        linked_pairs.append((variables["parentId"], variables["childId"]))
        return {"data": {"addSubIssue": {"issue": {"number": 118}}}}

    result = gh_board.apply_wave_plan(
        plan,
        repo="acme/demo",
        preflight_labels=False,
        runner=_fake_runner,
        gql=_fake_gql,
    )
    assert result["id_map"]["ep1"] == 118
    assert created_bodies["Empty body sub"] == "Parent Epic: #118\n"
    assert created_bodies["Plain body sub"] == "Parent Epic: #118\n\nDo the thing."
    assert created_bodies["Already tagged"] == "Parent Epic: #118\n\nExisting."
    assert "Reused issue" not in created_bodies
    assert len(linked_pairs) == 4
    # Caller's plan dict must not have been mutated.
    assert plan["epics"][0]["sub_issues"][0]["body"] == ""
    assert plan["epics"][0]["sub_issues"][1]["body"] == "Do the thing."


def test_gh_board_audit_native_parent_links(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re as _re

    # 1. Partial GraphQL errors alongside valid repository node still resolve valid parents.
    def _partial_gql_runner(args: list[str], stdin_text: str | None = None) -> str:
        assert args == ["api", "graphql", "--input", "-"]
        payload = json.loads(stdin_text or "{}")
        pairs = _re.findall(r"(\w+)\s*:\s*issue\s*\(\s*number\s*:\s*(\d+)\s*\)", payload["query"])
        repo_node: dict[str, Any] = {}
        for alias, num_str in pairs:
            num = int(num_str)
            if num == 201:
                repo_node[alias] = {"parent": {"number": 118}}
            elif num == 202:
                repo_node[alias] = {"parent": None}
        return json.dumps({
            "data": {"repository": repo_node},
            "errors": [{"message": "Transient error on unrelated field"}],
        })

    assert gh_board.fetch_native_parent_links("acme/demo", [201, 202, 201], runner=_partial_gql_runner) == {201: 118}
    assert gh_board.fetch_native_parent_links("invalid-repo", [201], runner=_partial_gql_runner) == {}

    # 2. Zero GraphQL calls when every open level:L2 issue already has a body parent ref.
    gql_count = {"n": 0}

    def _counting_gql(args: list[str], stdin_text: str | None = None) -> str:
        gql_count["n"] += 1
        raise AssertionError("Should not invoke GraphQL when no candidate lacks a parent ref")

    already_linked = [
        {"number": 10, "title": "Body ref", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Parent Epic: #118"},
        {"number": 11, "title": "Epic itself", "state": "OPEN", "labels": [{"name": "level:L2"}, {"name": "type:epic"}], "body": ""},
    ]
    assert gh_board._enrich_native_parent_links("acme/demo", already_linked, runner=_counting_gql) == already_linked
    assert gql_count["n"] == 0

    # 3. Full audit CLI: native-linked issue #201 is NOT flagged; true orphan #202 IS flagged.
    def _audit_gh_mock(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps([
                {"number": 201, "title": "Native sub-issue", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
                {"number": 202, "title": "True orphan", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
                {"number": 203, "title": "Body linked", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Parent Epic: #118"},
            ])
        if args[:2] == ["pr", "list"]:
            return "[]"
        if args == ["api", "graphql", "--input", "-"]:
            return _partial_gql_runner(args, stdin_text)
        raise AssertionError(f"Unexpected gh command: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _audit_gh_mock)
    assert gh_board.main(["audit", "--repo", "acme/demo", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    orphans = [f["issue_number"] for f in report["findings"] if f["kind"] == "orphan_sub_issue"]
    assert orphans == [202]

    # 4. GraphQL / gh failure gracefully falls back without crashing audit.
    def _failing_gql_mock(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps([
                {"number": 201, "title": "Native sub-issue", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
            ])
        if args[:2] == ["pr", "list"]:
            return "[]"
        if args == ["api", "graphql", "--input", "-"]:
            raise RuntimeError("gh api graphql failed: offline")
        raise AssertionError(f"Unexpected gh command: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _failing_gql_mock)
    assert gh_board.main(["audit", "--repo", "acme/demo", "--json"]) == 0
    fallback_report = json.loads(capsys.readouterr().out)
    assert [f["issue_number"] for f in fallback_report["findings"] if f["kind"] == "orphan_sub_issue"] == [201]


@pytest.mark.parametrize(
    ("pat_a", "pat_b", "expected"),
    [
        ("scripts/a**b.py", "scripts/ax/yb.py", True),
        ("scripts/a**b.py", "scripts/a/b.py", True),
        ("scripts/foo**bar.py", "scripts/foo/x/bar.py", True),
        ("scripts/foo**.py", "scripts/foo/sub/bar.py", True),
        ("scripts/a**b.py", "scripts/ab.py", True),
        ("scripts/a**b**c.py", "scripts/ax/by/zc.py", True),
        ("scripts/foo**.py", "scripts/bar/sub/a.py", False),
        ("scripts/foo**.py", "scripts/foo/sub/a.md", False),
    ],
)
def test_gh_board_inline_globstar_variants(pat_a: str, pat_b: str, expected: bool) -> None:
    assert gh_board.globs_may_overlap(pat_a, pat_b) is expected
    assert gh_board.globs_may_overlap(pat_b, pat_a) is expected


def test_gh_board_check_disjoint_fails_before_resolve_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    empty_dir = tmp_path / "no_config"
    empty_dir.mkdir()
    monkeypatch.chdir(empty_dir)

    gh_calls: list[list[str]] = []

    def _fail_any_gh(args: list[str], stdin_text: str | None = None) -> str:
        gh_calls.append(list(args))
        raise AssertionError(f"gh must not be invoked (not even repo view) before --check-disjoint: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _fail_any_gh)

    plan_file = tmp_path / "overlap_no_repo.json"
    plan_file.write_text(
        json.dumps({
            "epics": [
                {"key": "ep1", "title": "Epic One", "owned_globs": ["scripts/foo**.py"]},
                {"key": "ep2", "title": "Epic Two", "owned_globs": ["scripts/foo/sub/bar.py"]},
            ]
        }),
        encoding="utf-8",
    )
    rc = gh_board.main(["apply-plan", "--file", str(plan_file), "--check-disjoint"])
    assert rc == 1
    err_out = capsys.readouterr().err
    assert "ep1" in err_out and "ep2" in err_out
    assert "Epic One" in err_out and "Epic Two" in err_out
    assert gh_calls == []


def test_bus_launch_missing_issue_binding_returns_structured_bus_user_error(
    tmp_path: Path,
) -> None:
    import subprocess
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "antigravity_project_id": "proj-demo",
                "github": {"repo": "acme/demo", "enforce_issue_binding": True},
            }
        ),
        encoding="utf-8",
    )
    brief = tmp_path / "brief.md"
    brief.write_text("# Task\nDo a thing.\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "slot": "l2_missing_issue",
                        "title": "Missing issue binding",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "owned_globs": ["src/demo.py"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "org_bus.py"),
            "launch",
            "--manifest",
            str(manifest),
            "--repo-root",
            str(tmp_path),
            "--ignore-disk-guard",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert "Traceback" not in proc.stdout
    payload = json.loads(proc.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert payload["error_type"] == "BusUserError"
    assert "missing --epic and --issue" in payload["error"]
    hint = payload["hint"]
    assert "--epic <N> --issue <M>" in hint
    assert "--standalone-issue <M>" in hint
    assert "--no-gh-issue" in hint


def test_org_bus_normalize_task_family_rejects_numeric_issue_ids() -> None:
    assert org_bus.normalize_task_family("1749") == "general"
    assert org_bus.normalize_task_family("#1901") == "general"
    assert org_bus.normalize_task_family(1974) == "general"
    assert org_bus.normalize_task_family("") == "general"
    assert org_bus.normalize_task_family(None) == "general"
    assert org_bus.normalize_task_family("bus-launch-ux") == "bus-launch-ux"
    assert org_bus.normalize_task_family("cellular_kernel") == "cellular_kernel"




