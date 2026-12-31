"""Behavioral tests for the /model-gearing skill, emergent interview, and CLI."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.docs_sync.s0_facts import collect_canonical_facts
from fractalpus.prompts.auto_invoke import (
    discover_known_commands,
    normalize_prompt_auto_invoke,
)
from fractalpus.skill_prefs.emergent_interview import (
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)
from fractalpus.skill_prefs.model_gearing_interview import (
    build_model_gearing_execution_spec,
    discover_enrolled_repos,
    generate_model_gearing_interview,
    inspect_model_gearing_state,
    render_multi_repo_gearing_table,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "fractalpus_cli.py"


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    import os

    run_env = dict(os.environ)
    run_env.setdefault("PYTHONNOUSERSITE", "1")
    existing_pp = run_env.get("PYTHONPATH", "")
    run_env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    )
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=run_env,
        timeout=30,
        check=False,
    )


def _load_canonical_config() -> dict:
    return json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))


def _canonical_test_models(cfg: dict | None = None) -> dict[str, str]:
    data = cfg if cfg is not None else _load_canonical_config()
    models_cfg = data["models"]
    gears_cfg = data["gears"]
    banned_cfg = data["banned_models"]
    child_only_bans = [s.lower() for s in banned_cfg["child_only_substrings"]]
    allowed_l0 = list(models_cfg["allowed_l0_models"])
    allowed_child = list(models_cfg["allowed_child_models"])
    allowed_peer = list(models_cfg["allowed_peer_sniper_models"])

    l0 = next(
        (m for m in allowed_l0 if any(b in m.lower() for b in child_only_bans)),
        str(models_cfg["l0"]),
    )
    l1 = str(gears_cfg["overdrive"]["models"]["l1"][0])
    worker = str(gears_cfg["high"]["models"]["worker"][0])
    l2 = next(
        (m for m in allowed_child if m not in {l1, worker} and m != models_cfg["l3_subagent"]),
        str(models_cfg["l2"]),
    )
    l3_subagent = str(models_cfg["l3_subagent"])
    peer_sniper = next((m for m in allowed_peer if m == l2), str(allowed_peer[0]))
    return {
        "l0": l0,
        "l1": l1,
        "l2": l2,
        "l3": worker,
        "l3_subagent": l3_subagent,
        "worker": worker,
        "subagent": l3_subagent,
        "peer_sniper": peer_sniper,
    }


def _load_slash_gate():
    gate_path = REPO_ROOT / "scripts" / "slash_command_syntax_gate.py"
    spec = importlib.util.spec_from_file_location("_slash_gate_mg", str(gate_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_model_gearing_interview_round1_and_round2_custom(tmp_path: Path) -> None:
    ctx = inspect_project_context(tmp_path)

    plan_r1 = generate_emergent_interview("model-gearing", ctx)
    assert plan_r1.skill_name == "model-gearing"
    assert len(plan_r1.rounds) == 1
    keys_r1 = [q.key for q in plan_r1.rounds[0].questions]
    assert keys_r1 == ["gearing_preset", "config_scope", "refresh_agents_md"]

    payload_r1 = render_ask_question_payload(plan_r1.rounds[0])
    assert len(payload_r1) == 3
    for item in payload_r1:
        assert item["question"]
        assert isinstance(item["options"], list) and len(item["options"]) >= 2
        assert isinstance(item["is_multi_select"], bool)

    # Alias normalization: model_gearing -> model-gearing
    plan_r2 = generate_emergent_interview(
        "model_gearing",
        ctx,
        prior_answers={"gearing_preset": "custom — Custom Per-Tier Tuning"},
    )
    assert plan_r2.skill_name == "model-gearing"
    assert len(plan_r2.rounds) == 2
    keys_r2 = [q.key for q in plan_r2.rounds[1].questions]
    for expected in (
        "auto_transmission",
        "gear_envelope",
        "model_l0",
        "model_l1",
        "model_l2",
        "model_l3",
        "model_worker",
        "model_subagent",
        "model_peer_sniper",
        "banned_models_policy",
    ):
        assert expected in keys_r2

    state = inspect_model_gearing_state(repo_root=tmp_path)
    assert isinstance(state["api_keys"]["OPENROUTER_API_KEY"], bool)
    assert isinstance(state["api_keys"]["JEV_API_KEY"], bool)
    assert state["candidates_by_tier"]["l1"]


@pytest.mark.parametrize(
    "preset,expected_auto,expected_gear",
    [
        ("auto_cruise", True, "cruise"),
        ("overdrive_frontier", False, "overdrive"),
        ("eco_savings", True, "eco"),
    ],
)
def test_build_execution_spec_presets(
    tmp_path: Path,
    preset: str,
    expected_auto: bool,
    expected_gear: str,
) -> None:
    ctx = inspect_project_context(tmp_path)
    spec = build_parameterized_execution_spec(
        "model-gearing",
        ctx,
        {"gearing_preset": preset, "config_scope": "repo"},
    )
    assert spec["schema_version"] == "1.0"
    assert spec["skill_name"] == "model-gearing"
    assert spec["preset"] == preset
    assert spec["scope"] == "repo"
    assert spec["gear_state"]["auto_transmission"] is expected_auto
    assert spec["gear_state"]["active_gear"] == expected_gear
    assert spec["models"]["l0"]
    assert spec["models"]["worker"]
    assert "dry_run" in spec["cli_commands"]
    assert "apply" in spec["cli_commands"]
    assert isinstance(spec["diff_lines"], list)
    assert isinstance(spec["summary_text"], str)


def test_build_execution_spec_custom_flexible_keys(tmp_path: Path) -> None:
    models = _canonical_test_models()
    ctx = inspect_project_context(tmp_path)
    spec = build_parameterized_execution_spec(
        "model-gearing",
        ctx,
        {
            "gearing_preset": "custom",
            "auto_transmission": "disabled",
            "gear_envelope": "eco..high",
            "model_l1": models["l1"],
            "worker": models["worker"],
            "models": {"l2": models["l2"]},
            "add_banned_substrings": "legacy-test-ban",
            "refresh_agents_md": "yes",
        },
    )
    assert spec["gear_state"]["auto_transmission"] is False
    assert spec["gear_state"]["min_gear"] == "eco"
    assert spec["gear_state"]["max_gear"] == "high"
    assert spec["models"]["l1"] == models["l1"]
    assert spec["models"]["l2"] == models["l2"]
    assert spec["models"]["worker"] == models["worker"]
    assert spec["banned_models"]["add_universal"] == ["legacy-test-ban"]
    assert spec["refresh_agents_md"] is True


def test_cli_gear_interview_payload_and_build_spec(tmp_path: Path) -> None:
    r_payload = _run_cli(
        "gear",
        "interview",
        "--repo",
        str(tmp_path),
        "--round",
        "1",
        "--ask-question-payload",
        "--json",
    )
    assert r_payload.returncode == 0, r_payload.stderr
    data = json.loads(r_payload.stdout)
    assert data["skill_name"] == "model-gearing"
    assert len(data["questions"]) == 3

    r_spec = _run_cli(
        "gear",
        "interview",
        "--repo",
        str(tmp_path),
        "--answers-json",
        json.dumps({"gearing_preset": "eco_savings", "config_scope": "repo"}),
        "--build-spec",
        "--json",
    )
    assert r_spec.returncode == 0, r_spec.stderr
    spec = json.loads(r_spec.stdout)
    assert spec["preset"] == "eco_savings"
    assert spec["gear_state"]["active_gear"] == "eco"


def test_cli_gear_apply_spec_dry_run_repo_global_and_agents_md(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    user_cfg = tmp_path / "global_config.json"
    env = {"FRACTALPUS_USER_CONFIG": str(user_cfg)}

    agents_md = repo_dir / "AGENTS.md"
    agents_md.write_text(
        "# Test Repo\n\n"
        "<!-- FRACTALPUS:MANAGED:START -->\n"
        "- **L0 (old-l0):** Executive\n"
        "- **L1 (old-l1):** Domain\n"
        "- **L2 (old-l2):** Feature\n"
        "- **Workers (old-worker):** Leaf\n"
        "<!-- FRACTALPUS:MANAGED:END -->\n\n"
        "## Custom Project Rules\n"
        "- Keep this exact user rule untouched.\n",
        encoding="utf-8",
    )

    models = _canonical_test_models()
    spec_payload = {
        "schema_version": "1.0",
        "skill_name": "model-gearing",
        "scope": "repo",
        "gear_state": {
            "auto_transmission": False,
            "default": "high",
            "active_gear": "high",
            "min_gear": "eco",
            "max_gear": "overdrive",
        },
        "models": models,
        "refresh_agents_md": True,
    }
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec_payload), encoding="utf-8")

    # 1. Dry-run must NOT create .ops/fractalpus.json or touch AGENTS.md
    r_dry = _run_cli(
        "gear",
        "apply-spec",
        "--spec-file",
        str(spec_file),
        "--repo",
        str(repo_dir),
        "--dry-run",
        "--json",
        env=env,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    dry_data = json.loads(r_dry.stdout)
    assert dry_data["dry_run"] is True
    assert dry_data["applied"] is False
    assert not (repo_dir / ".ops" / "fractalpus.json").exists()
    assert "old-l1" in agents_md.read_text(encoding="utf-8")

    # 2. Apply repo scope -> atomic BOM-less UTF-8 LF write + AGENTS.md refresh
    r_apply = _run_cli(
        "gear",
        "apply-spec",
        "--spec-file",
        str(spec_file),
        "--repo",
        str(repo_dir),
        "--json",
        env=env,
    )
    assert r_apply.returncode == 0, r_apply.stderr
    apply_data = json.loads(r_apply.stdout)
    assert apply_data["applied"] is True
    assert apply_data["agents_md_updated"] is True

    repo_cfg = repo_dir / ".ops" / "fractalpus.json"
    raw_bytes = repo_cfg.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes
    saved = json.loads(raw_bytes.decode("utf-8"))
    assert saved["gear_state"]["auto_transmission"] is False
    assert saved["gear_state"]["active_gear"] == "high"
    assert saved["models"]["l1"] == models["l1"]

    updated_agents_bytes = agents_md.read_bytes()
    assert not updated_agents_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in updated_agents_bytes
    updated_agents = updated_agents_bytes.decode("utf-8")
    assert f"- **L0 ({models['l0']}):**" in updated_agents
    assert f"- **L1 ({models['l1']}):**" in updated_agents
    assert f"- **L2 ({models['l2']}):**" in updated_agents
    assert f"- **Workers ({models['worker']}):**" in updated_agents
    assert "Keep this exact user rule untouched." in updated_agents

    # 3. Global scope writes only FRACTALPUS_USER_CONFIG, not a separate repo
    other_repo = tmp_path / "other_repo"
    other_repo.mkdir()
    r_global = _run_cli(
        "gear",
        "apply-spec",
        "--spec-file",
        str(spec_file),
        "--scope",
        "global",
        "--repo",
        str(other_repo),
        "--json",
        env=env,
    )
    assert r_global.returncode == 0, r_global.stderr
    assert user_cfg.is_file()
    g_bytes = user_cfg.read_bytes()
    assert not g_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in g_bytes
    assert not (other_repo / ".ops" / "fractalpus.json").exists()


def test_cli_gear_apply_spec_fail_closed_bans_and_envelope(tmp_path: Path) -> None:
    cfg = _load_canonical_config()
    models = _canonical_test_models(cfg)
    universal_ban = str(cfg["banned_models"]["universal_substrings"][0])
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    target = repo_dir / ".ops" / "fractalpus.json"
    user_cfg = tmp_path / "empty_user_cfg.json"
    base_env = {"FRACTALPUS_USER_CONFIG": str(user_cfg)}

    # Universal banned model rejected on both dry-run and apply
    banned_spec = {
        "scope": "repo",
        "models": {"l1": f"{universal_ban}-test-model"},
    }
    for extra in (("--dry-run",), ()):
        r = _run_cli(
            "gear",
            "apply-spec",
            "--spec-json",
            json.dumps(banned_spec),
            "--repo",
            str(repo_dir),
            *extra,
            "--json",
            env=base_env,
        )
        assert r.returncode == 1
        assert not target.exists()

    # Child-only banned substring rejected on non-L0 tier
    child_banned_spec = {
        "scope": "repo",
        "models": {"worker": models["l0"]},
    }
    r_child = _run_cli(
        "gear",
        "apply-spec",
        "--spec-json",
        json.dumps(child_banned_spec),
        "--repo",
        str(repo_dir),
        "--json",
        env=base_env,
    )
    assert r_child.returncode == 1
    assert not target.exists()

    # FRACTALPUS_BANNED_MODELS env var enforced fail-closed
    env_banned_spec = {
        "scope": "repo",
        "models": {"l2": "custom-forbidden-model-v1"},
    }
    r_env = _run_cli(
        "gear",
        "apply-spec",
        "--spec-json",
        json.dumps(env_banned_spec),
        "--repo",
        str(repo_dir),
        "--json",
        env={**base_env, "FRACTALPUS_BANNED_MODELS": "custom-forbidden"},
    )
    assert r_env.returncode == 1
    assert not target.exists()

    # Invalid gear envelope rejected cleanly without writing
    bad_env_spec = {
        "scope": "repo",
        "gear_state": {"min_gear": "overdrive", "max_gear": "eco", "active_gear": "cruise"},
    }
    r_bad = _run_cli(
        "gear",
        "apply-spec",
        "--spec-json",
        json.dumps(bad_env_spec),
        "--repo",
        str(repo_dir),
        "--json",
        env=base_env,
    )
    assert r_bad.returncode == 2
    assert not target.exists()


def test_skill_markdown_auto_invoke_and_docs_discovery() -> None:
    skill_path = REPO_ROOT / "skills" / "model-gearing" / "SKILL.md"
    raw = skill_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text.startswith("---\n")
    assert "name: model-gearing" in text
    assert "disable-slash-command: true" not in text

    gate = _load_slash_gate()
    violations = gate.scan_file(skill_path, root=REPO_ROOT)
    assert violations == [], f"slash syntax violations: {violations}"

    known = discover_known_commands(REPO_ROOT)
    assert "model-gearing" in known
    norm = normalize_prompt_auto_invoke("/model-gearing", repo_root=REPO_ROOT)
    assert norm.text == "[model-gearing](slashCommand;model-gearing)"

    facts = collect_canonical_facts(REPO_ROOT)
    assert "model-gearing" in facts["skills"]
    assert "model-gearing" in facts["user_invocable_skills"]

    rules_text = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert "[model-gearing](slashCommand;model-gearing)" in rules_text


def _write_hub_registry(hub_dir: Path, repos: list[Path]) -> None:
    hub_dir.mkdir(parents=True, exist_ok=True)
    registry = {
        "repos": {
            f"repo-{idx}": {"repo_dir": str(r), "name": r.name}
            for idx, r in enumerate(repos)
        }
    }
    (hub_dir / "autopilot_hub.json").write_text(
        json.dumps(registry, indent=2),
        encoding="utf-8",
    )


def test_all_enrolled_discovery_in_round1_interview_and_spec(tmp_path: Path) -> None:
    repo_a = tmp_path / "alpha-app"
    repo_b = tmp_path / "beta-service"
    repo_a.mkdir()
    repo_b.mkdir()
    hub_dir = tmp_path / "hub"
    _write_hub_registry(hub_dir, [repo_a, repo_b])

    discovered = discover_enrolled_repos(hub_dir=hub_dir)
    assert [p.name for p in discovered] == ["alpha-app", "beta-service"]

    state = inspect_model_gearing_state(repo_root=repo_a, hub_dir=hub_dir)
    assert state["enrolled_repo_names"] == ["alpha-app", "beta-service"]
    assert len(state["enrolled_repos"]) == 2

    ctx = inspect_project_context(repo_a)
    plan = generate_model_gearing_interview(ctx, repo_root=repo_a, hub_dir=hub_dir)
    assert len(plan.rounds) == 1
    scope_q = next(q for q in plan.rounds[0].questions if q.key == "config_scope")
    assert len(scope_q.options) == 3
    all_opt = next(opt for opt in scope_q.options if opt.startswith("all_enrolled"))
    assert "2 discovered" in all_opt
    assert "alpha-app" in all_opt
    assert "beta-service" in all_opt

    spec = build_model_gearing_execution_spec(
        ctx,
        {"gearing_preset": "eco_savings", "config_scope": "all-enrolled"},
        repo_root=repo_a,
        hub_dir=hub_dir,
    )
    assert spec["scope"] == "all_enrolled"
    assert spec["enrolled_repos"] == [str(repo_a.resolve()), str(repo_b.resolve())]

    # CLI interview with --hub-dir forwards enrolled repos cleanly
    r_cli = _run_cli(
        "gear",
        "interview",
        "--repo",
        str(repo_a),
        "--hub-dir",
        str(hub_dir),
        "--round",
        "1",
        "--ask-question-payload",
        "--json",
    )
    assert r_cli.returncode == 0, r_cli.stderr
    data = json.loads(r_cli.stdout)
    scope_opts = data["questions"][1]["options"]
    assert any("all_enrolled" in opt and "2 discovered" in opt for opt in scope_opts)

    table = render_multi_repo_gearing_table(
        [
            {
                "repo_name": "alpha-app",
                "before": {"gear_state": {"active_gear": "cruise", "min_gear": "eco", "max_gear": "overdrive"}, "models": {"l1": "old-l1"}},
                "after": {"gear_state": {"active_gear": "high", "min_gear": "eco", "max_gear": "overdrive"}, "models": {"l1": "new-l1"}},
                "diff_lines": ["Active gear: cruise -> high"],
            }
        ],
        dry_run=True,
    )
    assert "alpha-app" in table
    assert "cruise -> high" in table
    assert "dry-run" in table


def test_cli_gear_apply_spec_all_enrolled_dry_run_and_apply(tmp_path: Path) -> None:
    models = _canonical_test_models()
    repo_1 = tmp_path / "repo-one"
    repo_2 = tmp_path / "repo-two"
    repo_1.mkdir()
    repo_2.mkdir()
    for r in (repo_1, repo_2):
        (r / ".ops").mkdir()
        (r / ".ops" / "fractalpus.json").write_text(
            json.dumps(
                {
                    "gear_state": {
                        "auto_transmission": True,
                        "default": "cruise",
                        "active_gear": "cruise",
                        "min_gear": "eco",
                        "max_gear": "overdrive",
                    },
                    "models": {
                        "l0": models["l0"],
                        "l1": models["l1"],
                        "l2": models["l2"],
                        "worker": models["worker"],
                    },
                }
            ),
            encoding="utf-8",
        )
        (r / "AGENTS.md").write_text(
            "# Repo\n\n"
            "<!-- FRACTALPUS:MANAGED:START -->\n"
            "- **L0 (old-l0):** Exec\n"
            "- **L1 (old-l1):** Lead\n"
            "- **L2 (old-l2):** Feature\n"
            "- **Workers (old-worker):** Leaf\n"
            "<!-- FRACTALPUS:MANAGED:END -->\n",
            encoding="utf-8",
        )

    hub_dir = tmp_path / "hub"
    _write_hub_registry(hub_dir, [repo_1, repo_2])
    user_cfg = tmp_path / "user_cfg.json"
    env = {"FRACTALPUS_USER_CONFIG": str(user_cfg)}

    spec = {
        "schema_version": "1.0",
        "skill_name": "model-gearing",
        "scope": "all_enrolled",
        "gear_state": {
            "auto_transmission": False,
            "default": "high",
            "active_gear": "high",
            "min_gear": "eco",
            "max_gear": "overdrive",
        },
        "models": models,
        "refresh_agents_md": True,
    }
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    # Dry-run: emits per-repo Before -> After table and writes ZERO files
    r_dry = _run_cli(
        "gear",
        "apply-spec",
        "--spec-file",
        str(spec_file),
        "--scope",
        "all_enrolled",
        "--hub-dir",
        str(hub_dir),
        "--dry-run",
        "--json",
        env=env,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    dry_data = json.loads(r_dry.stdout)
    assert dry_data["ok"] is True
    assert dry_data["dry_run"] is True
    assert dry_data["applied"] is False
    assert dry_data["scope"] == "all_enrolled"
    assert len(dry_data["targets"]) == 2
    assert "repo-one" in dry_data["table"]
    assert "repo-two" in dry_data["table"]
    assert "cruise -> high" in dry_data["table"]
    for r in (repo_1, repo_2):
        saved = json.loads((r / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
        assert saved["gear_state"]["active_gear"] == "cruise"
        assert "old-l1" in (r / "AGENTS.md").read_text(encoding="utf-8")

    # Apply: atomically updates both repos (BOM-less UTF-8 LF) and refreshes AGENTS.md
    r_apply = _run_cli(
        "gear",
        "apply-spec",
        "--spec-file",
        str(spec_file),
        "--scope",
        "all_enrolled",
        "--hub-dir",
        str(hub_dir),
        "--json",
        env=env,
    )
    assert r_apply.returncode == 0, r_apply.stderr
    apply_data = json.loads(r_apply.stdout)
    assert apply_data["ok"] is True
    assert apply_data["dry_run"] is False
    assert apply_data["applied"] is True
    assert "applied" in apply_data["table"]
    for r in (repo_1, repo_2):
        cfg_bytes = (r / ".ops" / "fractalpus.json").read_bytes()
        assert not cfg_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in cfg_bytes
        saved = json.loads(cfg_bytes.decode("utf-8"))
        assert saved["gear_state"]["active_gear"] == "high"
        assert saved["gear_state"]["auto_transmission"] is False
        agents_bytes = (r / "AGENTS.md").read_bytes()
        assert not agents_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in agents_bytes
        assert f"- **L1 ({models['l1']}):**" in agents_bytes.decode("utf-8")


def test_cli_gear_apply_spec_all_enrolled_fail_closed_atomic_abort(tmp_path: Path) -> None:
    repo_1 = tmp_path / "clean-repo"
    repo_2 = tmp_path / "banned-repo"
    repo_1.mkdir()
    repo_2.mkdir()
    (repo_2 / ".ops").mkdir()
    # Repo 2 has a repo-local ban on the model we try to apply
    (repo_2 / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "gear_state": {"active_gear": "cruise", "min_gear": "eco", "max_gear": "overdrive"},
                "banned_models": {
                    "universal_substrings": ["repo2-local-ban"],
                    "child_only_substrings": [],
                },
            }
        ),
        encoding="utf-8",
    )
    repo_2_before = (repo_2 / ".ops" / "fractalpus.json").read_text(encoding="utf-8")

    hub_dir = tmp_path / "hub"
    _write_hub_registry(hub_dir, [repo_1, repo_2])
    user_cfg = tmp_path / "empty_user_cfg.json"
    env = {"FRACTALPUS_USER_CONFIG": str(user_cfg)}

    bad_spec = {
        "scope": "all_enrolled",
        "gear_state": {"active_gear": "high", "min_gear": "eco", "max_gear": "overdrive"},
        "models": {"l2": "repo2-local-ban-model-x"},
    }
    r_fail = _run_cli(
        "gear",
        "apply-spec",
        "--spec-json",
        json.dumps(bad_spec),
        "--scope",
        "all_enrolled",
        "--hub-dir",
        str(hub_dir),
        "--json",
        env=env,
    )
    assert r_fail.returncode == 1
    err_payload = json.loads(r_fail.stderr)
    assert err_payload["ok"] is False
    assert err_payload["applied"] is False
    # Zero files written across BOTH repos!
    assert not (repo_1 / ".ops" / "fractalpus.json").exists()
    assert (repo_2 / ".ops" / "fractalpus.json").read_text(encoding="utf-8") == repo_2_before
