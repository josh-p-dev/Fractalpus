"""Comprehensive test suite for Fractalpus config loading, propagation, CLI, and public repo hygiene."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_loader  # noqa: E402
import fractal_topology_guard  # noqa: E402
import fractalpus_cli  # noqa: E402
import pcp_engine  # noqa: E402
import session_start  # noqa: E402
import shift_staleness_guard  # noqa: E402

# Public hygiene regexes: catch accidental machine-local user paths, credentials, and private keys.
_HYGIENE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("macos_user_path", re.compile(r"/Users/[A-Za-z0-9._-]+")),
    ("linux_home_path", re.compile(r"/home/[A-Za-z0-9._-]+")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{30,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("rfc1918_ip", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
)


@pytest.fixture(autouse=True)
def _isolate_ambient_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent machine-local user configs and ambient env vars from leaking into tests."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
        "FRACTALPUS_PEER_SNIPER_EFFORT",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_WORKTREE_ROOT",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CURRENT_STATE_PATH",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_LEVEL",
        "PCP_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)


def _empty_workspace(tmp_path: Path) -> Path:
    empty = tmp_path / "empty_workspace"
    empty.mkdir(parents=True, exist_ok=True)
    return empty


def _run_cli(*args: str, env_extra: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_config_loads_cleanly(tmp_path: Path) -> None:
    empty = _empty_workspace(tmp_path)
    cfg = config_loader.load_config(cwd=empty, plugin_root=REPO_ROOT)
    assert isinstance(cfg, dict)
    models = cfg.get("models")
    assert isinstance(models, dict)
    for tier in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
        assert isinstance(models.get(tier), str) and models[tier].strip(), f"missing model tier: {tier}"
    sb = config_loader.resolve_shift_budgets(cwd=empty, cfg=cfg)
    assert sb["yellow_steps"] > 0
    assert sb["red_steps"] > sb["yellow_steps"]
    assert sb["pcp_rotation_compactions"] >= 1
    assert cfg.get("github", {}).get("peer_swarms") == []
    gh = config_loader.resolve_github(cwd=empty, cfg=cfg)
    assert gh["repo"] == ""
    assert gh["enforce_issue_binding"] is True
    assert gh["require_sub_issues_per_wave"] is True
    assert set(gh["labels"]) == {"status", "level", "priority", "type"}
    assert "status:blocked" in gh["labels"]["status"]
    assert config_loader.resolve_peer_swarms(cwd=empty, cfg=cfg) == []


def test_single_source_config_propagates_to_runtime_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "custom_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    custom_cfg = {
        "org_name": "AcmeSwarm",
        "models": {
            "l0": "custom-l0-model",
            "l1": "custom-l1-model",
            "l2": "custom-l2-model",
            "worker": "custom-worker-model",
            "subagent": "custom-subagent-model",
            "peer_sniper": "custom-sniper-model",
        },
        "banned_models": {
            "universal_substrings": ["legacy-bad-model"],
            "child_only_substrings": ["custom-l0-model"],
        },
        "shift_budgets": {
            "yellow_steps": 42,
            "red_steps": 84,
            "pcp_rotation_compactions": 3,
            "red_compactions": 6,
        },
    }
    (ops / "fractalpus.json").write_text(json.dumps(custom_cfg, indent=2), encoding="utf-8")

    mission = {
        "status": "active",
        "revision": 1,
        "scope_repo": str(repo),
        "superseded_by": None,
        "authorized_by": "tester",
        "updated_utc": "2026-12-18T00:00:00Z",
    }
    (ops / "MISSION.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
    (ops / "CURRENT.md").write_text("# Test Board\nAll green.\n", encoding="utf-8")

    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))

    # 1. config_loader
    loaded = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
    assert config_loader.resolve_model("l0", cfg=loaded) == "custom-l0-model"
    assert config_loader.resolve_model("l1", cfg=loaded) == "custom-l1-model"
    assert config_loader.resolve_model("l2", cfg=loaded) == "custom-l2-model"
    assert config_loader.resolve_model("worker", cfg=loaded) == "custom-worker-model"
    assert config_loader.is_model_banned("legacy-bad-model", allow_l0=True, cfg=loaded)[0] is True
    assert config_loader.is_model_banned("custom-l0-model", allow_l0=False, cfg=loaded)[0] is True

    # 2. pcp_engine template rendering & config loading
    rendered = config_loader.render_template_vars(
        "L0={{MODEL_L0}} L1={{MODEL_L1}} L2={{MODEL_L2}} W={{MODEL_WORKER}} BAN={{BANNED_MODELS}}",
        cwd=repo,
        cfg=loaded,
    )
    assert "custom-l0-model" in rendered
    assert "custom-l1-model" in rendered
    assert "custom-l2-model" in rendered
    assert "custom-worker-model" in rendered
    assert "legacy-bad-model" in rendered
    pcp_cfg = pcp_engine.load_org_config(repo)
    assert pcp_cfg["models"]["l1"] == "custom-l1-model"

    # 3. session_start hook injection
    inj = session_start.build_session_injection({"cwd": str(repo), "workspacePaths": [str(repo)]})
    assert "injectSteps" in inj
    text = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "ACMESWARM" in text
    assert "custom-l0-model" in text
    assert "custom-l1-model" in text
    assert "custom-l2-model" in text
    assert "custom-worker-model" in text
    assert "legacy-bad-model" in text
    assert "Fractal Topology Mandate" in text
    assert "fractalpus bus launch-one" in text

    # 4. shift_staleness_guard thresholds
    thresholds = shift_staleness_guard._load_thresholds(str(repo))
    assert thresholds["yellow_steps"] == 42.0
    assert thresholds["red_steps"] == 84.0
    assert thresholds["red_compactions"] == 6.0

    # 5. org_bus (reads config_loader / resolves custom models & enforces custom bans)
    import org_bus  # noqa: E402
    assert org_bus.resolve_default_model("l0", cwd=repo) == "custom-l0-model"
    assert org_bus.resolve_default_model("l1", cwd=repo) == "custom-l1-model"
    assert org_bus.resolve_default_model("l2", cwd=repo) == "custom-l2-model"
    assert org_bus.resolve_default_model("worker", cwd=repo) == "custom-worker-model"
    org_bus.validate_child_model("custom-l1-model", allow_l0=False, cwd=repo)
    with pytest.raises(ValueError):
        org_bus.validate_child_model("legacy-bad-model", allow_l0=True, cwd=repo)


def test_cli_init_adapts_brand_new_repo(tmp_path: Path) -> None:
    new_repo = tmp_path / "fresh_project"
    proc = _run_cli(
        "init",
        str(new_repo),
        "--project",
        "FreshApp",
        "--mission",
        "Build something reliable.",
        "--codex-hooks",
    )
    assert proc.returncode == 0, proc.stderr

    assert (new_repo / ".ops" / "fractalpus.json").is_file()
    assert (new_repo / ".ops" / "MISSION.json").is_file()
    assert (new_repo / ".ops" / "CURRENT.md").is_file()
    assert (new_repo / "AGENTS.md").is_file()
    assert (new_repo / ".codex" / "hooks.json").is_file()
    assert (new_repo / ".codex" / "run_hook.py").is_file()

    # Verify stamped MISSION.json passes fail-closed session_start validation!
    mission = json.loads((new_repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    ok, reason = pcp_engine.validate_mission_authority(mission, new_repo)
    assert ok is True, f"MISSION.json failed validation: {reason}"

    # Verify session_start injects the new repo's mission & board
    inj = session_start.build_session_injection({"cwd": str(new_repo), "workspacePaths": [str(new_repo)]})
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "FreshApp" in msg
    assert "Build something reliable." in msg


def test_cli_models_set_updates_atomically(tmp_path: Path) -> None:
    repo = tmp_path / "models_repo"
    init_proc = _run_cli("init", str(repo))
    assert init_proc.returncode == 0, init_proc.stderr

    cfg_path = repo / ".ops" / "fractalpus.json"
    before = json.loads(cfg_path.read_text(encoding="utf-8"))
    orig_shift_budgets = before["shift_budgets"]

    set_proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--l0",
        "model-alpha-high",
        "--l1",
        "model-alpha-med",
        "--l2",
        "model-beta-high",
        "--worker",
        "model-beta-med",
        "--ban",
        "deprecated-x,deprecated-y",
    )
    assert set_proc.returncode == 0, set_proc.stderr

    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert after["models"]["l0"] == "model-alpha-high"
    assert after["models"]["l1"] == "model-alpha-med"
    assert after["models"]["l2"] == "model-beta-high"
    assert after["models"]["worker"] == "model-beta-med"
    assert after["banned_models"]["universal_substrings"] == ["deprecated-x", "deprecated-y"]
    # Unrelated keys preserved
    assert after["shift_budgets"] == orig_shift_budgets

    # Confirm no leftover .tmp files
    tmp_leftovers = list((repo / ".ops").glob("*.tmp"))
    assert tmp_leftovers == []


def test_cli_preset_list_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = _empty_workspace(tmp_path)
    monkeypatch.chdir(empty)
    assert fractalpus_cli.main(["preset", "--list"]) == 0
    list_out = capsys.readouterr().out
    assert "balanced" in list_out
    assert "budget-fast" in list_out
    assert "frontier-heavy" in list_out

    for preset_name in ("balanced", "budget-fast", "frontier-heavy"):
        repo = tmp_path / f"preset_repo_{preset_name}"
        assert fractalpus_cli.main(["init", str(repo)]) == 0
        assert fractalpus_cli.main(["preset", preset_name, "--repo", str(repo)]) == 0
        capsys.readouterr()

        cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
        assert isinstance(cfg.get("models"), dict) and cfg["models"].get("worker")
        assert isinstance(cfg.get("banned_models"), dict)
        assert isinstance(cfg["banned_models"].get("universal_substrings"), list)
        assert isinstance(cfg["banned_models"].get("child_only_substrings"), list)

        # Ensure config_loader reads the applied preset without crashing!
        loaded = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
        banned = config_loader.resolve_banned_substrings(allow_l0=True, cfg=loaded)
        assert isinstance(banned, tuple)
        assert config_loader.is_model_banned("carbon-test", allow_l0=True, cfg=loaded)[0] is True


def test_cli_doctor_json(tmp_path: Path) -> None:
    repo = tmp_path / "doc_repo"
    assert _run_cli("init", str(repo)).returncode == 0
    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    assert {"plugin_config", "repo_config", "git", "hooks_json", "topology_config", "topology_guard_hook", "github_board"} <= set(by_name)
    assert by_name["topology_config"]["status"] == "PASS", by_name["topology_config"]
    assert by_name["topology_guard_hook"]["status"] == "PASS", by_name["topology_guard_hook"]
    assert by_name["github_board"]["status"] == "PASS", by_name["github_board"]


def test_default_topology_config_presets_and_pcp_headers(tmp_path: Path) -> None:
    empty = _empty_workspace(tmp_path)
    topo = config_loader.resolve_topology(cwd=empty)
    assert topo["fanout_law"] == {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "org_bus:L3",
        "L3": "swarm:subagent",
    }
    assert topo["enforce_topology_hook"] is True
    assert topo["forbid_direct_code_edits_at"] == ["L0", "L1"]
    assert ".ops/**" in topo["allowed_coordinator_edit_globs"]
    assert topo["max_parallel_l1"] is None
    assert topo["max_parallel_l2_per_l1"] is None
    assert topo["max_workers_per_l2"] is None
    assert topo["max_parallel_l3_per_l2"] is None
    assert topo["max_subagents_per_l3"] is None
    assert topo["l2_direct_edit_soft_limit"] == 0
    assert topo["l2_enforce_mode"] == "strict"

    for preset_name in ("preset-balanced.json", "preset-budget-fast.json", "preset-frontier-heavy.json"):
        data = json.loads((REPO_ROOT / "examples" / preset_name).read_text(encoding="utf-8"))
        assert data.get("topology") == topo, preset_name

    tv = config_loader.template_vars(cwd=empty)
    assert tv["MAX_PARALLEL_L1"] == "unlimited"
    assert tv["MAX_PARALLEL_L2_PER_L1"] == "unlimited"
    assert tv["MAX_WORKERS_PER_L2"] == "unlimited"
    assert tv["MAX_PARALLEL_L3_PER_L2"] == "unlimited"
    assert tv["MAX_SUBAGENTS_PER_L3"] == "unlimited"
    assert isinstance(tv["MODEL_L3"], str) and tv["MODEL_L3"].strip()
    assert isinstance(tv["MODEL_L3_SUBAGENT"], str) and tv["MODEL_L3_SUBAGENT"].strip()
    assert config_loader.is_model_banned(tv["MODEL_L3"], allow_l0=False, cwd=empty)[0] is False
    assert config_loader.is_model_banned(tv["MODEL_L3_SUBAGENT"], allow_l0=False, cwd=empty)[0] is False

    for lvl, needle in (
        ("l0.md", "fractalpus bus launch-one --level L1"),
        ("l1.md", "fractalpus bus launch-one --level L2"),
        ("l2.md", 'swarm{action:"add"'),
    ):
        raw = (REPO_ROOT / "pcp" / "levels" / lvl).read_text(encoding="utf-8")
        rendered = config_loader.render_template_vars(raw, cwd=empty)
        assert needle in rendered, lvl
        assert "WHY Fractalpus Parallelism Works" in rendered, lvl
        assert "{{MAX_PARALLEL_" not in rendered, lvl
        assert "{{MAX_WORKERS_" not in rendered, lvl


def test_fractal_topology_guard_enforcement(tmp_path: Path) -> None:
    repo = tmp_path / "topo_repo"
    repo.mkdir(parents=True)
    cwd = str(repo)

    # 1. L0 and L1 direct code edits are blocked with exact org_bus.py command and WHY
    for lvl, expected_target in (("L0", "L1"), ("L1", "L2")):
        res = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": lvl,
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        assert res["decision"] == "deny", res
        reason = res["reason"]
        assert "[FRACTAL-TOPOLOGY GUARD]" in reason
        assert f"fractalpus bus launch-one --level {expected_target}" in reason
        assert "isolated context windows" in reason
        assert "max_parallel_l1=unbounded (physics-bounded)" in reason
        assert "max_parallel_l2_per_l1=unbounded (physics-bounded)" in reason
        assert "max_workers_per_l2=unbounded (physics-bounded)" in reason

        # Flat swarm add at L0/L1 is also blocked
        sw = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": lvl,
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "flat-worker"}},
        })
        assert sw["decision"] == "deny", sw
        assert f"fractalpus bus launch-one --level {expected_target}" in sw["reason"]

        # Coordinator metadata paths are allowed
        for rel in (
            ".ops/CURRENT.md",
            ".ops/pcp/project.md",
            "shifts/SHIFT_HANDOFF.md",
            "shifts/SHIFT_HANDOFF.json",
            "work/deliverable.md",
            "work/DONE.json",
            "work/task_brief.md",
        ):
            ok = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(repo / rel)}},
            })
            assert ok["decision"] == "allow", f"{lvl} {rel}: {ok}"

        # Non-add swarm action is allowed
        st = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": lvl,
            "toolCall": {"name": "swarm", "args": {"action": "status"}},
        })
        assert st["decision"] == "allow", st

    # 2. Strict 4-tier default blocks L2 direct product edits and native swarm add;
    #    worker (and L3) may edit code and use swarm add freely.
    assert fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })["decision"] == "deny"
    assert fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    })["decision"] == "deny"
    assert fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "worker",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })["decision"] == "allow"
    assert fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "worker",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    })["decision"] == "allow"

    # 3. Shift-card level resolution (without explicit payload level key)
    pcp_engine.mint_shift_card(
        conversation_id="conv-l1-guard-test",
        level="L1",
        role="coordinator",
        slot="l1_test",
        workspace_root=repo,
        strict_index=True,
    )
    sc_deny = fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "conversationId": "conv-l1-guard-test",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "main.py")}},
    })
    assert sc_deny["decision"] == "deny" and "fractalpus bus launch-one --level L2" in sc_deny["reason"]

    # 4. PreInvocation turn-start reminder for L0/L1 and L2->L3 contract, silent on invocationNum > 0
    rem = fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L0", "invocationNum": 0})
    rem_msg = rem["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert rem_msg.startswith("[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one")
    assert "\n" not in rem_msg
    rem_pc = fractal_topology_guard.handle_payload(
        {"cwd": cwd, "level": "L0", "invocationNum": 1, "postCompaction": True}
    )
    rem_pc_msg = rem_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[FRACTAL-TOPOLOGY GUARD]" in rem_pc_msg
    assert "fractalpus board" in rem_pc_msg
    assert "Epics & Sub-Issues" in rem_pc_msg
    assert "--epic <N> --issue <M>" in rem_pc_msg
    assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L0", "invocationNum": 1}) == {}
    l2_rem = fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L2", "invocationNum": 0})
    l2_rem_msg = l2_rem["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert l2_rem_msg.startswith("[FRACTAL-TOPOLOGY GUARD] L2 | GREEN |")
    assert "\n" not in l2_rem_msg
    l2_pc = fractal_topology_guard.handle_payload(
        {"cwd": cwd, "level": "L2", "invocationNum": 1, "postCompaction": True}
    )
    l2_pc_msg = l2_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[FRACTAL-TOPOLOGY GUARD]" in l2_pc_msg
    assert "Active caller level is L2 (`org_bus:L3`)" in l2_pc_msg
    assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L2", "invocationNum": 1}) == {}

    # 5. Codex payload format returns hookSpecificOutput deny
    cx = fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "L1",
        "tool_name": "Write",
        "tool_input": {"file_path": str(repo / "lib" / "core.py")},
    })
    assert cx["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "fractalpus bus launch-one --level L2" in cx["hookSpecificOutput"]["permissionDecisionReason"]

    # 6. enforce_topology_hook: false disables guard cleanly
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"topology": {"enforce_topology_hook": False}}),
        encoding="utf-8",
    )
    assert fractal_topology_guard.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })["decision"] == "allow"
    assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L0", "invocationNum": 0}) == {}


def test_resolve_github_overrides_and_legacy_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_GITHUB_REPO", raising=False)
    empty = _empty_workspace(tmp_path)
    default_gh = config_loader.resolve_github(cwd=empty)
    assert default_gh["repo"] == ""
    assert default_gh["enforce_issue_binding"] is True
    assert default_gh["require_sub_issues_per_wave"] is True
    assert default_gh["labels"] == {
        "status": ["status:ready", "status:in-progress", "status:in-review", "status:blocked"],
        "level": ["level:l0", "level:l1", "level:l2", "level:l3"],
        "priority": ["priority:p0", "priority:p1", "priority:p2"],
        "type": ["type:epic", "type:feature", "type:bug", "type:hygiene"],
    }
    assert default_gh["peer_swarms"] == []

    # All 3 presets carry the exact github pillar config
    for preset_name in ("preset-balanced.json", "preset-budget-fast.json", "preset-frontier-heavy.json"):
        data = json.loads((REPO_ROOT / "examples" / preset_name).read_text(encoding="utf-8"))
        assert data.get("github") == {
            "repo": "",
            "enforce_issue_binding": True,
            "require_sub_issues_per_wave": True,
            "labels": default_gh["labels"],
            "peer_swarms": [],
        }, preset_name

    # Legacy .ops/ORG_CONFIG.json fallback maps cleanly into github.*
    repo = tmp_path / "gh_cfg_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "ORG_CONFIG.json").write_text(
        json.dumps({
            "github_repo": "legacy-org/legacy-repo",
            "github_board": {"require_issue_binding": False},
            "peer_swarms": [{"name": "Partner", "owner_label": "owner:partner", "min_ready_feature_tickets": 2}],
        }),
        encoding="utf-8",
    )
    leg_gh = config_loader.resolve_github(cwd=repo, cfg=config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT))
    assert leg_gh["repo"] == "legacy-org/legacy-repo"
    assert leg_gh["enforce_issue_binding"] is False
    assert leg_gh["peer_swarms"][0]["owner_label"] == "owner:partner"

    # Per-repo .ops/fractalpus.json overrides legacy ORG_CONFIG.json
    (ops / "fractalpus.json").write_text(
        json.dumps({
            "github": {
                "repo": "acme/modern-repo",
                "enforce_issue_binding": True,
                "require_sub_issues_per_wave": False,
                "labels": {"status": ["status:ready", "status:done"]},
                "peer_swarms": [{"name": "Beta", "owner_label": "owner:beta", "min_ready_feature_tickets": 3}],
            }
        }),
        encoding="utf-8",
    )
    mod_gh = config_loader.resolve_github(cwd=repo, cfg=config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT))
    assert mod_gh["repo"] == "acme/modern-repo"
    assert mod_gh["enforce_issue_binding"] is True
    assert mod_gh["require_sub_issues_per_wave"] is False
    assert mod_gh["labels"]["status"] == ["status:ready", "status:done"]
    assert mod_gh["labels"]["level"] == ["level:l0", "level:l1", "level:l2", "level:l3"]
    assert mod_gh["peer_swarms"][0]["owner_label"] == "owner:beta"


def test_org_bus_github_issue_and_done_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import org_bus  # noqa: E402

    monkeypatch.delenv("FRACTALPUS_GITHUB_REPO", raising=False)
    repo = tmp_path / "enforced_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/app", "enforce_issue_binding": True}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="missing --epic and --issue"):
        org_bus._enforce_gh_issue_binding(slot="l2_a", level="L2", epic_issue="", ticket_issue="", cwd=repo)
    with pytest.raises(ValueError, match="missing --issue"):
        org_bus._enforce_gh_issue_binding(slot="l2_b", level="L2", epic_issue="10", ticket_issue="", cwd=repo)
    with pytest.raises(ValueError, match="missing --epic"):
        org_bus._enforce_gh_issue_binding(slot="l1_a", level="L1", epic_issue="", ticket_issue="11", cwd=repo)

    # Allowed cases
    org_bus._enforce_gh_issue_binding(slot="l1_ok", level="L1", epic_issue="10", ticket_issue="10", cwd=repo)
    org_bus._enforce_gh_issue_binding(slot="l2_ok", level="L2", epic_issue="10", ticket_issue="11", cwd=repo)
    org_bus._enforce_gh_issue_binding(slot="l2_chore", level="L2", epic_issue="", ticket_issue="", no_gh_issue=True, cwd=repo)
    org_bus._enforce_gh_issue_binding(slot="l0_ok", level="L0", epic_issue="", ticket_issue="", cwd=repo)

    # DONE.json gate when bound via sibling pcp_card.json
    out_dir = tmp_path / "shift_out"
    out_dir.mkdir()
    deliv = out_dir / "deliverable.md"
    deliv.write_text("# Done\nEvidence.\n", encoding="utf-8")
    done_path = out_dir / "DONE.json"
    pcp_engine.mint_shift_card(
        conversation_id="cid-pytest-gh",
        level="L2",
        role="builder",
        slot="l2_pytest_gh",
        workspace_root=repo,
        epic_issue="10",
        ticket_issue="11",
        deliverable_path=str(deliv),
        done_sentinel=str(done_path),
        output_card=out_dir / "pcp_card.json",
        strict_index=True,
    )

    done_path.write_text(json.dumps({
        "slot": "l2_pytest_gh",
        "status": "completed",
        "conversation_id": "cid-pytest-gh",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-18T00:00:00Z",
    }), encoding="utf-8")
    assert any(e.startswith("missing_gh_issue_sync:") for e in org_bus.validate_json_packet(done_path, "done"))

    done_path.write_text(json.dumps({
        "slot": "l2_pytest_gh",
        "status": "completed",
        "conversation_id": "cid-pytest-gh",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-18T00:00:00Z",
        "gh_issue_updated": True,
        "pr_url": "https://github.com/acme/app/pull/42",
    }), encoding="utf-8")
    assert any(e.startswith("missing_pr_sha_citation:") for e in org_bus.validate_json_packet(done_path, "done"))

    done_path.write_text(json.dumps({
        "slot": "l2_pytest_gh",
        "status": "completed",
        "conversation_id": "cid-pytest-gh",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-18T00:00:00Z",
        "gh_issue_updated": True,
        "pr_url": "https://github.com/acme/app/pull/42",
        "head_sha": "deadbeef",
    }), encoding="utf-8")
    assert org_bus.validate_json_packet(done_path, "done") == []


def test_cli_init_github_autodetect(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plain = tmp_path / "plain_repo"
    assert fractalpus_cli.main(["init", str(plain)]) == 0
    plain_cfg = json.loads((plain / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert plain_cfg["github"]["repo"] == ""

    gh_https = tmp_path / "gh_https_repo"
    gh_https.mkdir()
    subprocess.run(["git", "init", str(gh_https)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(gh_https), "remote", "add", "origin", "https://github.com/acme/widget.git"],
        check=True,
        capture_output=True,
    )
    assert fractalpus_cli.main(["init", str(gh_https)]) == 0
    https_cfg = json.loads((gh_https / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert https_cfg["github"]["repo"] == "acme/widget"

    gh_ssh = tmp_path / "gh_ssh_repo"
    gh_ssh.mkdir()
    subprocess.run(["git", "init", str(gh_ssh)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(gh_ssh), "remote", "add", "origin", "git@github.com:acme/gadget.git"],
        check=True,
        capture_output=True,
    )
    assert fractalpus_cli.main(["init", str(gh_ssh)]) == 0
    capsys.readouterr()
    ssh_cfg = json.loads((gh_ssh / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert ssh_cfg["github"]["repo"] == "acme/gadget"


def test_gh_board_and_org_bus_self_tests() -> None:
    for script in ("gh_board.py", "org_bus.py"):
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / script), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{script} failed:\n{proc.stdout}\n{proc.stderr}"
        assert "PASS:" in proc.stdout, proc.stdout


def test_l3_config_schema_presets_and_loader_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = _empty_workspace(tmp_path)

    # 1. _FALLBACK_DEFAULTS stays in lockstep with fractalpus.config.json for L3 keys
    plugin_cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    fb = config_loader._FALLBACK_DEFAULTS
    assert isinstance(plugin_cfg["models"]["l3"], str) and plugin_cfg["models"]["l3"].strip()
    assert isinstance(plugin_cfg["models"]["l3_subagent"], str) and plugin_cfg["models"]["l3_subagent"].strip()
    assert fb["models"]["l3"] == plugin_cfg["models"]["l3"]
    assert fb["models"]["l3_subagent"] == plugin_cfg["models"]["l3_subagent"]
    assert fb["github"]["labels"]["level"] == plugin_cfg["github"]["labels"]["level"] == [
        "level:l0",
        "level:l1",
        "level:l2",
        "level:l3",
    ]
    assert fb["topology"] == plugin_cfg["topology"]
    assert fb["chief_of_staff"]["allow_at_levels"] == plugin_cfg["chief_of_staff"]["allow_at_levels"] == [
        "L0",
        "L1",
        "L2",
        "L3",
    ]

    # 2. Schema covers all L3 keys and preserves additionalProperties: false
    schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))
    props = schema["properties"]
    assert props["models"]["additionalProperties"] is False
    assert "l3" in props["models"]["properties"]
    assert "l3_subagent" in props["models"]["properties"]
    assert "l3" in props["interactive_defaults"]["properties"]["level"]["enum"]
    assert props["chief_of_staff"]["additionalProperties"] is False
    assert "L3" in props["chief_of_staff"]["properties"]["allow_at_levels"]["items"]["enum"]
    topo_schema = props["topology"]
    assert topo_schema["additionalProperties"] is False
    assert topo_schema["properties"]["fanout_law"]["additionalProperties"] is False
    assert "L3" in topo_schema["properties"]["fanout_law"]["properties"]
    assert topo_schema["properties"]["max_parallel_l3_per_l2"]["minimum"] == 0
    assert topo_schema["properties"]["max_subagents_per_l3"]["minimum"] == 0
    assert topo_schema["properties"]["l2_direct_edit_soft_limit"]["minimum"] == 0
    assert topo_schema["properties"]["l2_enforce_mode"]["enum"] == ["off", "nudge", "strict"]

    # 3. All 3 presets carry valid, allowed, unbanned L3 models & chief_of_staff levels
    for preset_name in ("preset-balanced.json", "preset-budget-fast.json", "preset-frontier-heavy.json"):
        pdata = json.loads((REPO_ROOT / "examples" / preset_name).read_text(encoding="utf-8"))
        exp_l3 = pdata["models"]["l3"]
        exp_l3_sub = pdata["models"]["l3_subagent"]
        assert isinstance(exp_l3, str) and exp_l3.strip(), preset_name
        assert isinstance(exp_l3_sub, str) and exp_l3_sub.strip(), preset_name
        allowed_child = set(pdata["models"]["allowed_child_models"])
        assert exp_l3 in allowed_child, preset_name
        assert exp_l3_sub in allowed_child, preset_name
        assert config_loader.is_model_banned(exp_l3, allow_l0=False, cfg=pdata)[0] is False, preset_name
        assert config_loader.is_model_banned(exp_l3_sub, allow_l0=False, cfg=pdata)[0] is False, preset_name
        assert pdata["chief_of_staff"]["allow_at_levels"] == ["L0", "L1", "L2", "L3"], preset_name

    # 4. Tier normalization maps L3 & L3 subagent aliases
    for raw_key in ("3", "level3", "level-3", "level_3", "L3", " LEVEL-3 "):
        assert config_loader._normalize_tier_key(raw_key) == "l3", raw_key
    for raw_key in ("l3_subagent", "l3-subagent", "L3_SUBAGENT", " L3-subagent "):
        assert config_loader._normalize_tier_key(raw_key) == "l3_subagent", raw_key

    # 5. Env overrides for FRACTALPUS_MODEL_L3 and FRACTALPUS_MODEL_L3_SUBAGENT
    monkeypatch.setenv("FRACTALPUS_MODEL_L3", "synth-l3-env")
    monkeypatch.setenv("FRACTALPUS_MODEL_L3_SUBAGENT", "synth-l3-sub-env")
    loaded = config_loader.load_config(cwd=empty, plugin_root=REPO_ROOT)
    assert loaded["models"]["l3"] == "synth-l3-env"
    assert loaded["models"]["l3_subagent"] == "synth-l3-sub-env"
    assert config_loader.resolve_model("level-3", cfg=loaded) == "synth-l3-env"
    assert config_loader.resolve_model("l3-subagent", cfg=loaded) == "synth-l3-sub-env"

    tv = config_loader.template_vars(cwd=empty, cfg=loaded)
    assert tv["MODEL_L3"] == "synth-l3-env"
    assert tv["MODEL_L3_SUBAGENT"] == "synth-l3-sub-env"
    assert tv["MAX_PARALLEL_L3_PER_L2"] == "unlimited"
    assert tv["MAX_SUBAGENTS_PER_L3"] == "unlimited"

    # 6. resolve_role_model_override and resolve_allowed_models include l3 & l3_subagent
    role_cfg = json.loads(json.dumps(plugin_cfg))
    role_cfg["models"]["l3"] = "custom-l3-tier"
    role_cfg["models"]["l3_subagent"] = "custom-l3-sub-tier"
    role_cfg["models"]["role_overrides"]["builder"] = "level-3"
    role_cfg["models"]["role_overrides"]["verifier"] = "l3-subagent"
    assert config_loader.resolve_role_model_override("builder", cfg=role_cfg) == "custom-l3-tier"
    assert config_loader.resolve_role_model_override("verifier", cfg=role_cfg) == "custom-l3-sub-tier"
    allowed = config_loader.resolve_allowed_models(allow_l0=False, cfg=role_cfg)
    assert "custom-l3-tier" in allowed
    assert "custom-l3-sub-tier" in allowed

    # 7. resolve_topology parses L3 keys and validates l2_enforce_mode / int bounds
    topo_cfg = {
        "topology": {
            "fanout_law": {"L3": "swarm:custom_sub"},
            "max_parallel_l3_per_l2": 7,
            "max_subagents_per_l3": 9,
            "l2_direct_edit_soft_limit": 3,
            "l2_enforce_mode": "STRICT",
        }
    }
    topo = config_loader.resolve_topology(cwd=empty, cfg=topo_cfg)
    assert topo["fanout_law"]["L3"] == "swarm:custom_sub"
    assert topo["max_parallel_l3_per_l2"] == 7
    assert topo["max_subagents_per_l3"] == 9
    assert topo["l2_direct_edit_soft_limit"] == 3
    assert topo["l2_enforce_mode"] == "strict"

    bad_topo_cfg = {
        "topology": {
            "max_parallel_l3_per_l2": 0,
            "max_subagents_per_l3": True,
            "l2_direct_edit_soft_limit": -2,
            "l2_enforce_mode": "invalid-mode",
        }
    }
    bad_topo = config_loader.resolve_topology(cwd=empty, cfg=bad_topo_cfg)
    assert bad_topo["max_parallel_l3_per_l2"] is None
    assert bad_topo["max_subagents_per_l3"] is None
    assert bad_topo["l2_direct_edit_soft_limit"] == 0
    assert bad_topo["l2_enforce_mode"] == "strict"


def test_cli_upgrade_migration_note_local_and_from_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "mig_note_repo"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    assert _run_cli("init", str(repo)).returncode == 0
    capsys.readouterr()

    # Local upgrade --dry-run (JSON)
    rc_local_json = fractalpus_cli.main([
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--json",
    ])
    assert rc_local_json == 0
    data_local = json.loads(capsys.readouterr().out)
    assert data_local["migration_note"] == fractalpus_cli.MIGRATION_NOTE_V1_2

    # Local upgrade --dry-run (human)
    rc_local_txt = fractalpus_cli.main([
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
    ])
    assert rc_local_txt == 0
    assert fractalpus_cli.MIGRATION_NOTE_V1_2 in capsys.readouterr().out

    # --from-github --dry-run (JSON + human)
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "1" * 40},
    )
    rc_gh_json = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--json",
    ])
    assert rc_gh_json == 0
    data_gh = json.loads(capsys.readouterr().out)
    assert data_gh["migration_note"] == fractalpus_cli.MIGRATION_NOTE_V1_2

    rc_gh_txt = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
    ])
    assert rc_gh_txt == 0
    assert fractalpus_cli.MIGRATION_NOTE_V1_2 in capsys.readouterr().out


def test_cli_upgrade_from_github_force_reinstall_and_copy_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Verify _pip_install_from_github CLI args with and without force_reinstall
    captured_cmds: list[list[str]] = []

    class _FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def _fake_run(cmd: list[str], **_kwargs: object) -> _FakeProc:
        captured_cmds.append(list(cmd))
        proc = _FakeProc()
        if "doctor" in cmd and "--json" in cmd:
            proc.stdout = json.dumps({"ok": True, "checks": []})
        return proc

    monkeypatch.setattr(fractalpus_cli.subprocess, "run", _fake_run)
    ok_normal, _ = fractalpus_cli._pip_install_from_github("fractalpus @ git+https://example.invalid/repo.git@main")
    assert ok_normal is True
    assert "--force-reinstall" not in captured_cmds[-1]
    assert "--no-deps" not in captured_cmds[-1]

    ok_force, _ = fractalpus_cli._pip_install_from_github(
        "fractalpus @ git+https://example.invalid/repo.git@main",
        force_reinstall=True,
    )
    assert ok_force is True
    assert "--force-reinstall" in captured_cmds[-1]
    assert "--no-deps" in captured_cmds[-1]

    # 2. Verify SHA change at same SemVer and --force trigger force_reinstall=True
    repo = tmp_path / "force_repo"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    assert fractalpus_cli.main(["init", str(repo)]) == 0
    # Seed an existing real copy directory install
    installed_copy = plugins_dir / "fractalpus"
    installed_copy.mkdir(parents=True)
    (installed_copy / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": fractalpus_cli.get_plugin_version(REPO_ROOT)}),
        encoding="utf-8",
    )
    (installed_copy / "stale_marker.txt").write_text("stale", encoding="utf-8")
    capsys.readouterr()

    pip_calls: list[tuple[str, bool]] = []

    def _fake_pip(spec: str, *, force_reinstall: bool = False) -> tuple[bool, str]:
        pip_calls.append((spec, force_reinstall))
        return True, "installed"

    monkeypatch.setattr(fractalpus_cli, "_pip_install_from_github", _fake_pip)
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "a" * 40},
    )

    rc1 = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc1 == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["pip"]["force_reinstall"] is True
    assert pip_calls[-1][1] is True
    assert p1["migration_note"] == fractalpus_cli.MIGRATION_NOTE_V1_2
    # Existing copy install stayed in copy mode and was refreshed
    assert p1["plugin_refresh"]["status"] == "refreshed"
    assert p1["plugin_refresh"]["install_mode_after"] == "copy"
    assert "refreshed copy install from" in p1["plugin_refresh"]["reason"]

    # Same SHA, no --force -> force_reinstall is False
    rc2 = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["pip"]["force_reinstall"] is False
    assert pip_calls[-1][1] is False

    # Same SHA, WITH --force -> force_reinstall is True
    rc3 = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--force",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc3 == 0
    p3 = json.loads(capsys.readouterr().out)
    assert p3["pip"]["force_reinstall"] is True
    assert pip_calls[-1][1] is True

    # New SHA at same SemVer -> force_reinstall is True
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "b" * 40},
    )
    rc4 = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc4 == 0
    p4 = json.loads(capsys.readouterr().out)
    assert p4["pip"]["force_reinstall"] is True
    assert pip_calls[-1][1] is True


def test_cli_models_show_and_status_display_role_overrides(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "overrides_repo"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    cfg = {
        "models": {
            "l0": "tier-l0-model",
            "l1": "tier-l1-model",
            "l2": "tier-l2-model",
            "worker": "tier-worker-model",
            "subagent": "tier-sub-model",
            "peer_sniper": "tier-sniper-model",
            "aliases": {
                "tier-worker-model": "aliased-worker-model",
                "short-alias": "expanded-model",
            },
            "role_overrides": {
                "chief_of_staff": "worker",
                "researcher": "short-alias",
                "verifier": "literal-verifier-model",
            },
        }
    }
    (ops / "fractalpus.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # models show --json
    rc_m_json = fractalpus_cli.main(["models", "show", "--repo", str(repo), "--json"])
    assert rc_m_json == 0
    m_data = json.loads(capsys.readouterr().out)
    assert m_data["role_overrides"]["chief_of_staff"] == "aliased-worker-model"
    assert m_data["role_overrides"]["researcher"] == "expanded-model"
    assert m_data["role_overrides"]["verifier"] == "literal-verifier-model"

    # models show (human)
    rc_m_txt = fractalpus_cli.main(["models", "show", "--repo", str(repo)])
    assert rc_m_txt == 0
    m_out = capsys.readouterr().out
    assert "Role overrides:" in m_out
    assert "chief_of_staff" in m_out and "-> aliased-worker-model" in m_out
    assert "researcher" in m_out and "-> expanded-model" in m_out

    # status --json
    rc_s_json = fractalpus_cli.main([
        "status",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc_s_json == 0
    s_data = json.loads(capsys.readouterr().out)
    assert s_data["role_overrides"] == m_data["role_overrides"]

    # status (human)
    rc_s_txt = fractalpus_cli.main([
        "status",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
    ])
    assert rc_s_txt == 0
    s_out = capsys.readouterr().out
    assert "Role overrides:" in s_out
    assert "chief_of_staff" in s_out and "-> aliased-worker-model" in s_out


def test_public_repo_hygiene_scanner() -> None:
    skip_dirs = {".git", ".ops", "__pycache__", ".pytest_cache", ".venv"}
    text_exts = {
        ".py",
        ".json",
        ".md",
        ".tmpl",
        ".toml",
        ".svg",
        ".txt",
        ".yaml",
        ".yml",
        ".sh",
        ".ps1",
        ".cfg",
        ".ini",
    }
    this_file = Path(__file__).resolve()
    hits: list[str] = []
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if path.resolve() == this_file:
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.name.startswith(".") and path.name != ".gitignore":
            continue
        if path.suffix.lower() not in text_exts and path.name not in {"LICENSE", ".gitignore"}:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = path.relative_to(REPO_ROOT)
        for label, pat in _HYGIENE_PATTERNS:
            for match in pat.finditer(content):
                line_no = content.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line_no}: matched {label}")
    assert hits == [], "Public repo hygiene scanner found issues:\n" + "\n".join(hits)


def test_show_overrides_none_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    empty_repo = tmp_path / "empty_repo"
    (empty_repo / ".ops").mkdir(parents=True)
    rc = config_loader.main(["--cwd", str(empty_repo), "--show-overrides"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "No config overrides active" in captured.out


def test_show_overrides_layers_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"models": {"l1": "gemini-repo-l1", "l2": "gemini-repo-l2"}}),
        encoding="utf-8",
    )
    (ops / "fractalpus.local.json").write_text(
        json.dumps({"models": {"l2": "gemini-local-l2"}}),
        encoding="utf-8",
    )
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    monkeypatch.setenv("FRACTALPUS_MODEL_L0", "gemini-env-l0")

    rc = config_loader.main(["--cwd", str(repo), "--show-overrides"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Active config overrides (3):" in out
    assert 'models.l0 = "gemini-env-l0"' in out
    assert "[env:FRACTALPUS_MODEL_L0]" in out
    assert 'models.l1 = "gemini-repo-l1"' in out
    assert "[repo:.ops/fractalpus.json]" in out
    assert 'models.l2 = "gemini-local-l2"' in out
    assert "[repo:.ops/fractalpus.local.json]" in out
    # Must stay compact — unrelated keys like shift_budgets.yellow_steps must not appear.
    assert "shift_budgets.yellow_steps" not in out


def test_show_overrides_cli_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "cli_repo"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "owner/sample-repo"}}),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["FRACTALPUS_USER_CONFIG"] = str(tmp_path / "no_user.json")
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "config_loader.py"), "--cwd", str(repo), "--show-overrides"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert 'github.repo = "owner/sample-repo"' in proc.stdout
    assert "[repo:.ops/fractalpus.json]" in proc.stdout


def test_config_loader_cli_help_without_flags(capsys: pytest.CaptureFixture[str]) -> None:
    rc = config_loader.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "--show-overrides" in out

