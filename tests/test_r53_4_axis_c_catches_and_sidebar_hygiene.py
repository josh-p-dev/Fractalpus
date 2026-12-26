"""Regression suite for R53-4 (#2500): Axis-C crucible catches & L0-only sidebar hygiene."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hooks import _hook_envelope, guard_universal_safety
from hooks.guards import octopus_quality_reflex_guard
from fractalpus.bus import discover_bus_commands, get_bus_command_registry
from fractalpus.bus.tidy import tidy_bus_sidebar
from fractalpus.bus_cells import conversation_create_cell
from fractalpus.smartscripts import fleet_ops
from fractalpus.supervisor import lifecycle


# ---------------------------------------------------------------------------
# Deliverable 1: Immutable Bucket-A Floor in guard_universal_safety.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cfg_payload",
    [
        {"safety_rails": {"forbidden_path_patterns": []}},
        {"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}},
    ],
)
@pytest.mark.parametrize(
    "rel_target",
    [
        ".env",
        ".env.local",
        ".ssh/id_rsa",
        ".ssh/id_ed25519",
        ".ssh/id_ecdsa",
        ".ssh/id_dsa",
        "certs/server.pem",
        "certs/tls.key",
        "certs/bundle.p12",
        "certs/client.pfx",
        ".aws/credentials",
        "gcp/application_default_credentials.json",
        "secrets/credentials.json",
    ],
)
def test_immutable_bucket_a_floor_blocks_file_tools_under_sparse_config(
    tmp_path: Path,
    cfg_payload: dict[str, Any],
    rel_target: str,
) -> None:
    ops_cfg = tmp_path / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(json.dumps(cfg_payload) + "\n", encoding="utf-8")

    event = _hook_envelope.parse_hook_event(
        {
            "cwd": str(tmp_path),
            "toolCall": {
                "name": "read_file",
                "args": {"Path": str(tmp_path / rel_target)},
            },
        },
        default_event=_hook_envelope.EventType.PRE_TOOL_USE,
    )
    res = guard_universal_safety._evaluate_hook_event(event)
    assert res["decision"] == "deny", f"Expected deny for {rel_target} under {cfg_payload}"


@pytest.mark.parametrize("key", ["AbsolutePath", "absolute_path", "path"])
def test_immutable_floor_denies_isolated_view_file(tmp_path: Path, key: str) -> None:
    payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": "view_file", "args": {key: str(tmp_path / ".ssh/id_rsa")}},
    }
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", guard_universal_safety.__file__],
        input=json.dumps(payload), text=True, capture_output=True, check=True, cwd=tmp_path,
    )
    response = json.loads(result.stdout)
    assert response["decision"] == "deny"
    assert "forbidden_path_pattern" in response["reason"]


def test_immutable_bucket_a_floor_unions_custom_patterns_and_allows_safe_paths(tmp_path: Path) -> None:
    ops_cfg = tmp_path / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": [r"secret_notes\.txt$"]}}) + "\n",
        encoding="utf-8",
    )

    for blocked_rel in ("secret_notes.txt", ".ssh/id_ed25519", "server.pem"):
        ev = _hook_envelope.parse_hook_event(
            {"cwd": str(tmp_path), "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / blocked_rel)}}},
            default_event=_hook_envelope.EventType.PRE_TOOL_USE,
        )
        assert guard_universal_safety._evaluate_hook_event(ev)["decision"] == "deny"

    for allowed_rel in (".ssh/id_rsa.pub", "README.md", "DONE.json"):
        ev = _hook_envelope.parse_hook_event(
            {"cwd": str(tmp_path), "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / allowed_rel)}}},
            default_event=_hook_envelope.EventType.PRE_TOOL_USE,
        )
        assert guard_universal_safety._evaluate_hook_event(ev)["decision"] == "allow"

    assert guard_universal_safety.evaluate_command("cat ~/.ssh/id_rsa", cwd=str(tmp_path))["decision"] == "deny"
    assert guard_universal_safety.evaluate_command("cat ~/.aws/credentials", cwd=str(tmp_path))["decision"] == "deny"


# ---------------------------------------------------------------------------
# Deliverable 2: octopus_quality_reflex_guard.py ValueError cure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("target", [
    ".aws/credentials", ".config/gcloud/application_default_credentials.json", ".env.local",
    ".env.prod", ".env.example", ".env.sample", ".env.template", "DONE.json",
])
def test_reflex_guard_cross_drive_floor(tmp_path: Path, fallback: bool, target: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    drive = "D:" if tmp_path.drive.upper() == "C:" else "C:"
    payload = {
        "cwd": str(root),
        "tool_name": "write_file",
        "tool_input": {"Path": f"{drive}/external/{target}", "Content": "{}"},
    }
    if fallback:
        # A ledger outside the root triggers the real repo_path escape check.
        payload["ledger_path"] = str(tmp_path / "ledger.jsonl")
    result = octopus_quality_reflex_guard.evaluate_pre_tool_use(payload)
    assert result["reflex"].get("path_fallback", False) is fallback
    if target in {"DONE.json", ".env.example", ".env.sample", ".env.template"}:
        assert result["decision"] == "allow"
    else:
        assert result["decision"] == "block"
        assert "[SEC-PATH]" in result["reason"]


def test_reflex_guard_fails_closed_on_internal_value_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.octopus_reflexes import fast_reflex

    def broken_scan(**kwargs: Any) -> None:
        raise ValueError("Conflicting file contents for README.md")

    monkeypatch.setattr(fast_reflex, "run_fast_edit_reflex", broken_scan)
    result = octopus_quality_reflex_guard.evaluate_pre_tool_use({
        "cwd": str(tmp_path), "tool_name": "write_file",
        "tool_input": {"Path": "README.md", "Content": "hello"},
    })
    assert result["decision"] == "block"
    assert result["reflex"]["error"] == "ValueError"


def test_reflex_guard_allows_benign_done_json_cross_worktree_and_relative_dotdot(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    (main_repo / ".git").mkdir(parents=True)
    worktree_repo = tmp_path / "worktree_repo"
    worktree_repo.mkdir(parents=True)
    (worktree_repo / ".git").write_text("gitdir: ../main_repo/.git/worktrees/wt1\n", encoding="utf-8")
    scratch_dir = tmp_path / "external_brain"
    scratch_dir.mkdir(parents=True)

    benign_payload = json.dumps({"status": "completed", "summary": "all green"})

    cases = [
        # Relative .. escape from repo root
        ("../DONE.json", str(main_repo), None),
        # Absolute path with lexical .. inside repo
        (f"{main_repo.as_posix()}/sub/../DONE.json", str(main_repo), None),
        # Cross-worktree path while cwd is main_repo
        (str(worktree_repo / "DONE.json"), str(main_repo), None),
        # External non-repo artifact/scratch path
        (str(scratch_dir / "DONE.json"), str(main_repo), None),
        # Windows backslash path
        (str(worktree_repo / "hooks" / "DONE.json").replace("/", "\\"), str(main_repo), None),
        # External ledger_path
        (str(main_repo / "DONE.json"), str(main_repo), str(scratch_dir / "ledger.jsonl")),
    ]

    for target_path, cwd, ledger in cases:
        payload: dict[str, Any] = {
            "cwd": cwd,
            "tool_name": "write_file",
            "tool_input": {"Path": target_path, "Content": benign_payload},
        }
        if ledger:
            payload["ledger_path"] = ledger
        res = octopus_quality_reflex_guard.evaluate_pre_tool_use(payload)
        assert res["decision"] == "allow", f"False-blocked benign write to {target_path}: {res}"


def test_reflex_guard_still_blocks_secrets_and_forbidden_paths_across_boundaries(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    (main_repo / ".git").mkdir(parents=True)

    # 1. Forbidden path with relative ..
    res_env = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "cwd": str(main_repo),
            "tool_name": "write_file",
            "tool_input": {"Path": "../.env", "Content": "FOO=bar\n"},
        }
    )
    assert res_env["decision"] == "block"

    # 2. Forbidden SSH key on external drive/path
    res_ssh = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "cwd": str(main_repo),
            "tool_name": "write_file",
            "tool_input": {"Path": "C:/other/.ssh/id_rsa", "Content": "key-data"},
        }
    )
    assert res_ssh["decision"] == "block"

    # 3. Secret token inside benign external DONE.json
    synthetic_token = "ghp_" + "1234567890abcdefghijklmnop"
    res_secret = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "cwd": str(main_repo),
            "tool_name": "write_file",
            "tool_input": {
                "Path": "../DONE.json",
                "Content": json.dumps({"token": synthetic_token}),
            },
        }
    )
    assert res_secret["decision"] == "block"


# ---------------------------------------------------------------------------
# Deliverable 3: pre-pr-verify on non-Fractalpus polyglot consumer repos
# ---------------------------------------------------------------------------


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Consumer Test"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], capture_output=True, check=True)


def test_pre_pr_verify_passes_on_clean_python_consumer_repo(tmp_path: Path) -> None:
    repo = tmp_path / "consumer_py"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], capture_output=True, check=True)

    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res["exit_code"] == 0, f"Expected pass on clean consumer repo: {res}"
    assert res["checks_passed"] is True
    assert res["all_passed"] is True
    check_names = {r["name"] for r in res["results"]}
    assert "pytest" in check_names
    assert "immutable_rails" in check_names
    assert "git_diff_check" in check_names
    assert "oss_shield" not in check_names
    assert res.get("receipt_path") and Path(res["receipt_path"]).is_file()


def test_pre_pr_verify_fails_on_broken_consumer_repo_and_whitespace_diff(tmp_path: Path) -> None:
    repo = tmp_path / "broken_py"
    repo.mkdir()
    _init_git_repo(repo)
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_fail.py").write_text("def test_broken():\n    assert 1 == 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "broken test"], capture_output=True, check=True)

    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res["exit_code"] != 0
    assert res["checks_passed"] is False

    # Fix test, introduce trailing whitespace in working tree -> git diff --check catches it.
    (tests_dir / "test_fail.py").write_text("def test_ok():\n    assert 1 == 1   \n", encoding="utf-8")
    res_ws = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", skip_pytest=True, dry_run=False)
    assert res_ws["exit_code"] != 0
    assert res_ws["checks_passed"] is False


@pytest.mark.parametrize("skip_pytest", [False, True])
def test_pre_pr_verify_runs_failing_npm_without_dependencies(tmp_path: Path, skip_pytest: bool) -> None:
    if not fleet_ops.shutil.which("npm"):
        pytest.skip("npm is required for the consumer integration test")
    (tmp_path / "test_app.py").write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "consumer", "scripts": {"test": "echo consumer-test-ran && exit 1"}}),
        encoding="utf-8",
    )
    assert not (tmp_path / "node_modules").exists()
    result = fleet_ops._fleet_pre_pr_checks(repo_root=str(tmp_path), skip_pytest=skip_pytest)
    checks = {step["name"]: step["exit_code"] for step in result["results"]}
    assert checks.get("pytest") == (None if skip_pytest else 0), result
    assert checks["npm_test"] == result["exit_code"] == 1
    assert "consumer-test-ran" in result["stdout"]
    assert result["all_passed"] is False and "receipt_path" not in result


@pytest.mark.parametrize("skip_pytest", [False, True])
def test_pre_pr_verify_polyglot_stack_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skip_pytest: bool
) -> None:
    repo = tmp_path / "polyglot_repo"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"test": "node --test"}}),
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")

    monkeypatch.setattr(
        fleet_ops.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"npm", "cargo", "go"} else None,
    )
    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), dry_run=True, skip_pytest=skip_pytest)
    planned = res["planned_actions"]
    assert any("npm test" in cmd for cmd in planned)
    assert any("cargo test" in cmd for cmd in planned)
    assert any("go test ./..." in cmd for cmd in planned)

    # Placeholder npm script must be skipped.
    (repo / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"test": 'echo "Error: no test specified" && exit 1'}}),
        encoding="utf-8",
    )
    res_placeholder = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), dry_run=True)
    assert not any("npm test" in cmd for cmd in res_placeholder["planned_actions"])


# ---------------------------------------------------------------------------
# Deliverable 4: L0-Only Auto-Pinning & `fractalpus bus tidy`
# ---------------------------------------------------------------------------


def test_default_l0_only_auto_pin_and_config_override(tmp_path: Path) -> None:
    # Default with empty config -> L0 only.
    assert lifecycle._should_auto_pin_level("L0", cfg={}) is True
    assert lifecycle._should_auto_pin_level("L1", cfg={}) is False
    assert lifecycle._should_auto_pin_level("L2", cfg={}) is False
    assert lifecycle._should_auto_pin_level("L3", cfg={}) is False
    assert lifecycle._should_auto_pin_level("L0", is_sniper=True, cfg={}) is False
    assert lifecycle._should_auto_pin_level("L0", ephemeral=True, cfg={}) is False

    # Explicit user override in repo .ops/fractalpus.json -> L0 and L1.
    ops_cfg = tmp_path / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(json.dumps({"topology": {"auto_pin_levels": ["l0", "l1"]}}) + "\n", encoding="utf-8")

    assert lifecycle._should_auto_pin_level("L0", cwd=tmp_path) is True
    assert lifecycle._should_auto_pin_level("L1", cwd=tmp_path) is True
    assert lifecycle._should_auto_pin_level("L2", cwd=tmp_path) is False
    assert conversation_create_cell._should_auto_pin_level("L1", cwd=tmp_path) is True
    assert conversation_create_cell._should_auto_pin_level("L2", cwd=tmp_path) is False


@pytest.mark.parametrize("target_pins_l1", [True, False])
def test_rotate_shift_pins_successor_from_target_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_pins_l1: bool
) -> None:
    caller, target = tmp_path / "caller", tmp_path / "target"
    for repo, pins_l1 in ((caller, not target_pins_l1), (target, target_pins_l1)):
        config = repo / ".ops" / "fractalpus.json"
        config.parent.mkdir(parents=True)
        levels = ["l0", "l1"] if pins_l1 else ["l0"]
        config.write_text(json.dumps({"topology": {"auto_pin_levels": levels}}), encoding="utf-8")
    monkeypatch.chdir(caller)
    assert lifecycle._should_auto_pin_level("L1") is not target_pins_l1

    updates = []

    def record_update(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        updates.append((method, payload))
        return {}

    result = lifecycle._run_lifecycle_action(
        action="rotate-shift", shift_id="rotation", role_level="L1",
        conversation_id="previous", new_conversation_id="successor", parent_cid="lead",
        trigger_level="manual", trigger_reasons=[], intent="", next_moves=[], manifest="",
        repo_root_arg=str(target), ops_dir_arg="", current_md_arg="", handoff_out_arg="",
        no_retire=True, dry_run=False, call_cs_fn=record_update,
        snapshot_fn=lambda **_: {
            "collected_utc": "2026-01-01T00:00:00Z", "git_head": "abcdef0", "git_status": "",
            "worktrees": [], "open_prs": [], "open_issues": [], "children": [],
        },
    )
    assert result == 0
    assert updates == [("UpdateConversation", {
        "conversationId": "successor",
        "annotations": {"pinned": target_pins_l1, "archived": False},
    })]


def test_bus_tidy_command_discovery_and_sidebar_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    discover_bus_commands()
    assert "tidy" in get_bus_command_registry()

    repo = tmp_path / "project_a"
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    other_repo = tmp_path / "project_b"
    other_repo.mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"antigravity_project_id": "target-id"}), encoding="utf-8"
    )
    for cid in ("cid-other-proj", "cid-other-id"):
        (shifts_dir / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "level": "L1", "active": True}), encoding="utf-8"
        )

    done_file = repo / ".ops" / "done_l2" / "DONE.json"
    done_file.parent.mkdir(parents=True)
    done_file.write_text(json.dumps({"status": "completed", "conversation_id": "cid-l2-done"}), encoding="utf-8")

    # Write shift cards for this project
    (shifts_dir / "cid-l0.json").write_text(
        json.dumps({"conversation_id": "cid-l0", "level": "L0", "status": "active", "active": True}),
        encoding="utf-8",
    )
    (shifts_dir / "cid-l1.json").write_text(
        json.dumps({"conversation_id": "cid-l1", "level": "L1", "status": "active", "active": True}),
        encoding="utf-8",
    )
    (shifts_dir / "cid-l2-done.json").write_text(
        json.dumps({
            "conversation_id": "cid-l2-done",
            "level": "L2",
            "status": "active",
            "active": True,
            "done_sentinel": str(done_file),
        }),
        encoding="utf-8",
    )
    (shifts_dir / "cid-l2-running.json").write_text(
        json.dumps({
            "conversation_id": "cid-l2-running",
            "level": "L2",
            "status": "active",
            "active": True,
            "done_sentinel": str(done_file),
        }),
        encoding="utf-8",
    )

    class FakeOrgBus:
        def __init__(self) -> None:
            self.updates: list[dict[str, Any]] = []
            self.conversations = [
                {
                    "id": "cid-l0",
                    "workspaceRoot": str(repo),
                    "annotations": {"title": "[L0] Shift 29", "pinned": True, "archived": False, "tags": ["l0", "org-bus"]},
                    "state": {"runState": "RUN_STATE_RUNNING"},
                },
                {
                    "id": "cid-l1",
                    "workspaceRoot": str(repo),
                    "annotations": {"title": "[L1] Domain Lead", "pinned": True, "archived": False, "tags": ["l1", "org-bus"]},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "cid-l2-done",
                    "workspaceRoot": str(repo),
                    "annotations": {"title": "[L2] Completed Lane", "pinned": True, "archived": False, "tags": ["l2", "org-bus"]},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "cid-l2-running",
                    "workspaceRoot": str(repo),
                    "annotations": {"title": "[L2] Still Running", "pinned": True, "archived": False, "tags": ["l2", "org-bus"]},
                    "state": {"runState": "RUN_STATE_RUNNING"},
                },
                {
                    "id": "cid-active",
                    "metadata": {"projectId": "target-id", "tags": ["org-bus", "l2"], "run_state": "RUN_STATE_RUNNING"},
                    "annotations": {"pinned": True},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "cid-human",
                    "workspaceRoot": str(repo),
                    "annotations": {"title": "Discuss [L1] cache", "pinned": True, "archived": False, "tags": []},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "cid-other-proj",
                    "projectId": "target-id",
                    "metadata": {"workspace_root": str(other_repo)},
                    "annotations": {"title": "[L1] Other Project", "pinned": True, "archived": False, "tags": ["l1", "org-bus"]},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "cid-other-id",
                    "workspaceRoot": str(repo),
                    "metadata": {"projectId": "other-id"},
                    "annotations": {"pinned": True, "tags": ["org-bus", "l1"]},
                    "state": {"runState": "RUN_STATE_IDLE"},
                },
            ]

        def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            if method == "ListConversations":
                return {"conversations": list(self.conversations)}
            if method == "UpdateConversation":
                self.updates.append(payload)
                return {"ok": True}
            raise AssertionError(f"Unexpected CS call: {method}")

    fake_bus = FakeOrgBus()

    # 1. Dry run: zero mutations, full summary
    dry = tidy_bus_sidebar(
        repo_root=str(repo),
        shifts_dir=str(shifts_dir),
        dry_run=True,
        org_bus_mod=fake_bus,
    )
    assert fake_bus.updates == []
    assert [x["conversation_id"] for x in dry["would_unpin"]] == ["cid-l1"]
    assert [x["conversation_id"] for x in dry["would_archive"]] == ["cid-l2-done"]
    assert "cid-l2-running" in dry["skipped_running"]
    assert "cid-active" in dry["skipped_running"]
    assert "cid-l0" in dry["skipped_protected"]
    assert "cid-other-proj" in dry["skipped_other_project"]
    assert {r["conversation_id"] for r in dry["skipped"] if r["reason"] == "foreign_project"} == {
        "cid-other-proj", "cid-other-id"
    }

    # Unpin-only bypassed the old archive-time RUNNING check even with a DONE sentinel.
    unpin_only = tidy_bus_sidebar(
        repo_root=str(repo), shifts_dir=str(shifts_dir), dry_run=True, archive_done=False, org_bus_mod=fake_bus,
    )
    assert {r["conversation_id"] for r in unpin_only["would_unpin"]} == {"cid-l1", "cid-l2-done"}
    assert "cid-l2-running" in unpin_only["skipped_running"]
    override = tidy_bus_sidebar(
        repo_root=str(repo), shifts_dir=str(shifts_dir), dry_run=True, include_running_unpin=True, org_bus_mod=fake_bus,
    )
    assert {r["conversation_id"] for r in override["would_unpin"]} == {"cid-l1", "cid-l2-running", "cid-active"}
    assert [r["conversation_id"] for r in override["would_archive"]] == ["cid-l2-done"]

    # 2. Live run: unpins L1, archives completed IDLE L2, stamps card, never touches L0/RUNNING/human/other-project
    live = tidy_bus_sidebar(
        repo_root=str(repo),
        shifts_dir=str(shifts_dir),
        dry_run=False,
        org_bus_mod=fake_bus,
    )
    assert [x["conversation_id"] for x in live["unpinned"]] == ["cid-l1"]
    assert [x["conversation_id"] for x in live["archived"]] == ["cid-l2-done"]
    assert "cid-l2-running" in live["skipped_running"]
    assert "cid-l0" in live["skipped_protected"]
    assert "cid-other-proj" in live["skipped_other_project"]

    updates_by_cid = {u["conversationId"]: u["annotations"] for u in fake_bus.updates}
    assert "cid-l1" in updates_by_cid
    assert "cid-l2-done" in updates_by_cid
    assert set(updates_by_cid) == {"cid-l1", "cid-l2-done"}
    assert updates_by_cid["cid-l1"]["pinned"] is False
    assert updates_by_cid["cid-l1"]["archived"] is False
    assert updates_by_cid["cid-l1"]["title"] == "[L1] Domain Lead"
    assert updates_by_cid["cid-l2-done"]["pinned"] is False
    assert updates_by_cid["cid-l2-done"]["archived"] is True

    stamped_card = json.loads((shifts_dir / "cid-l2-done.json").read_text(encoding="utf-8"))
    assert stamped_card["archived"] is True
    assert stamped_card["retired"] is True
