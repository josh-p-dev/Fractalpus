"""Behavioral tests for universal durable skill preferences, schemas, NL parser, and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.skill_prefs import (
    GLOBAL_ENV_VAR,
    SKILL_SCHEMAS,
    SUPPORTED_SKILLS,
    SecretValueError,
    build_onboarding_plan,
    ensure_ops_git_exclude,
    parse_nl_overrides,
    reset_skill_config,
    resolve_skill_config,
    save_skill_config,
    validate_no_secrets,
)


class TestStoreAndPrecedence:
    def test_layered_precedence_and_sources(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        global_file = tmp_path / "global" / "skill_prefs.json"
        repo_dir = tmp_path / "repo"
        (repo_dir / ".git" / "info").mkdir(parents=True)
        monkeypatch.setenv(GLOBAL_ENV_VAR, str(global_file))

        # 1. Defaults only
        r0 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r0["onboarded"] is False
        assert r0["effective_config"]["host_count"] == 2
        assert r0["sources"]["host_count"] == "default"
        assert "host_count" in r0["missing_onboarding_keys"]

        # 2. Global overrides defaults
        save_skill_config("podcast", {"host_count": 3, "tone": "executive_brief"}, scope="global")
        r1 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r1["effective_config"]["host_count"] == 3
        assert r1["sources"]["host_count"] == "global"
        assert r1["effective_config"]["tone"] == "executive_brief"
        assert r1["sources"]["tone"] == "global"

        # 3. Repo overrides global
        save_skill_config("podcast", {"tone": "brutal_honesty"}, scope="repo", repo_root=repo_dir, mark_onboarded=True)
        r2 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r2["onboarded"] is True
        assert r2["effective_config"]["host_count"] == 3
        assert r2["sources"]["host_count"] == "global"
        assert r2["effective_config"]["tone"] == "brutal_honesty"
        assert r2["sources"]["tone"] == "repo"
        assert r2["missing_onboarding_keys"] == []

        # 4. Explicit overrides repo
        r3 = resolve_skill_config("podcast", repo_root=repo_dir, explicit_overrides={"tone": "calm_walk"})
        assert r3["effective_config"]["tone"] == "calm_walk"
        assert r3["sources"]["tone"] == "explicit"

        # 5. Reset repo reverts to global
        res = reset_skill_config("podcast", scope="repo", repo_root=repo_dir)
        assert res["removed_from"] == ["repo"]
        r4 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r4["effective_config"]["tone"] == "executive_brief"
        assert r4["sources"]["tone"] == "global"

    def test_worktree_gitdir_exclude_hygiene(self, tmp_path: Path) -> None:
        real_git_dir = tmp_path / "main_git" / "worktrees" / "wt1"
        (real_git_dir / "info").mkdir(parents=True)
        wt_dir = tmp_path / "wt1"
        wt_dir.mkdir()
        (wt_dir / ".git").write_text(f"gitdir: {real_git_dir}\n", encoding="utf-8")

        assert ensure_ops_git_exclude(wt_dir) is True
        exclude_content = (real_git_dir / "info" / "exclude").read_text(encoding="utf-8")
        assert ".ops/" in exclude_content.splitlines()

        # Idempotent second call does not duplicate
        assert ensure_ops_git_exclude(wt_dir) is True
        exclude_lines = (real_git_dir / "info" / "exclude").read_text(encoding="utf-8").splitlines()
        assert exclude_lines.count(".ops/") == 1
        assert not (wt_dir / ".gitignore").exists()

    @pytest.mark.parametrize(
        "prefix,suffix",
        [
            ("sk-", "or-v1-1234567890abcdef"),
            ("ghp_", "1234567890abcdef123456"),
            ("AIza", "SyDummyKeyValue12345"),
            ("Bearer ", "eyJhbGciOiJIUzI1NiJ9.payload"),
            ("-----BEGIN ", "RSA PRIVATE KEY-----\nMIIE..."),
        ],
    )
    def test_secret_hygiene_blocks_secrets(self, tmp_path: Path, prefix: str, suffix: str) -> None:
        bad_value = prefix + suffix
        with pytest.raises(SecretValueError):
            validate_no_secrets({"nested": [bad_value]})
        with pytest.raises(SecretValueError):
            save_skill_config("podcast", {"topic": bad_value}, scope="repo", repo_root=tmp_path)


class TestSchemasAndOnboardingPlan:
    def test_all_10_skills_have_valid_antigravity_schemas(self) -> None:
        assert len(SUPPORTED_SKILLS) == 10
        assert set(SKILL_SCHEMAS.keys()) == set(SUPPORTED_SKILLS)

        for skill in SUPPORTED_SKILLS:
            schema = SKILL_SCHEMAS[skill]
            assert schema["skill"] == skill
            assert isinstance(schema["defaults"], dict) and schema["defaults"]
            assert isinstance(schema["rounds"], list) and schema["rounds"]
            for rnd in schema["rounds"]:
                assert rnd["questions"]
                for q in rnd["questions"]:
                    assert q["options"], f"{skill}.{q['key']} must have options"
                    assert q["options"][0].startswith("(Recommended) "), (
                        f"{skill}.{q['key']} first option must start with '(Recommended) '"
                    )
                    assert isinstance(q["is_multi_select"], bool)
                    for opt in q["options"]:
                        assert opt in q["value_map"], f"{skill}.{q['key']} missing value_map for {opt!r}"

    def test_podcast_has_3_rounds_and_skips_nl_answered_questions(self) -> None:
        full_plan = build_onboarding_plan("podcast")
        assert full_plan["needs_onboarding"] is True
        assert len(full_plan["rounds"]) == 3

        partial_plan = build_onboarding_plan(
            "podcast",
            nl_overrides={
                "host_count": 1,
                "scope": "recent_git",
                "length_preset": "quick_memo",
            },
        )
        # Round 1 was completely answered, so it should be omitted and remaining rounds renumbered 1..2
        assert len(partial_plan["rounds"]) == 2
        assert [r["round"] for r in partial_plan["rounds"]] == [1, 2]
        assert set(partial_plan["skipped_keys"]) == {"host_count", "scope", "length_preset"}

        # Already onboarded without force -> no onboarding needed
        done_plan = build_onboarding_plan("podcast", onboarded=True, force=False)
        assert done_plan["needs_onboarding"] is False
        assert done_plan["rounds"] == []


class TestNLParser:
    def test_solo_memo_with_global_persist(self) -> None:
        res = parse_nl_overrides(
            "podcast",
            "Make a solo voice memo about the auth middleware, 5 min, calm late-night walk, "
            "using local kokoro, save as my default globally",
        )
        ov = res["overrides"]
        assert ov["host_count"] == 1
        assert ov["hosts"] == ["Maya"]
        assert ov["min_minutes"] == 4
        assert ov["max_minutes"] == 6
        assert ov["tone"] == "calm_walk"
        assert ov["tts_provider"] == "kokoro_local"
        assert ov["scope"] == "specific_topic"
        assert "auth middleware" in ov["topic"].lower()
        assert res["persist_requested"] is True
        assert res["persist_scope"] == "global"
        assert res["parser_tier"] == "S0"

    def test_three_host_panel_custom_names_and_range(self) -> None:
        res = parse_nl_overrides(
            "podcast",
            "3-host panel with hosts Maya, Leo, and Nova covering recent commits, "
            "15-25 min, brutal honesty roast, deep systems internals, gemini tts, pit crew metaphors",
        )
        ov = res["overrides"]
        assert ov["host_count"] == 3
        assert ov["hosts"] == ["Maya", "Leo", "Nova"]
        assert ov["scope"] == "recent_git"
        assert ov["min_minutes"] == 15
        assert ov["max_minutes"] == 25
        assert ov["length_preset"] == "custom"
        assert ov["tone"] == "brutal_honesty"
        assert ov["technical_level"] == "deep_systems"
        assert ov["tts_provider"] == "gemini_tts"
        assert ov["metaphor_pack"] == "pit_crew"

    def test_reconfigure_intent_across_skills(self) -> None:
        res = parse_nl_overrides("status", "reconfigure my preferences to JSON only for this repo")
        assert res["reconfigure_requested"] is True
        assert res["overrides"]["detail_level"] == "json_only"
        assert res["persist_scope"] == "repo"


class TestCLIRoundTrip:
    def test_skill_config_cli_round_trip(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        global_file = tmp_path / "global_prefs.json"
        repo_dir = tmp_path / "repo"
        (repo_dir / ".git" / "info").mkdir(parents=True)
        monkeypatch.setenv(GLOBAL_ENV_VAR, str(global_file))

        def run_cli(*cli_args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "fractalpus", "skill-config", *cli_args],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"CLI failed: {proc.stderr}\n{proc.stdout}"
            return json.loads(proc.stdout)

        # schema
        schema_out = run_cli("schema", "podcast", "--json")
        assert schema_out["skill"] == "podcast"
        assert len(schema_out["rounds"]) == 3

        # parse-nl
        nl_out = run_cli("parse-nl", "podcast", "--prompt", "duo banter 10-15 min script only", "--json")
        assert nl_out["overrides"]["host_count"] == 2
        assert nl_out["overrides"]["tts_provider"] == "script_only"

        # onboard-plan with prompt
        plan_out = run_cli(
            "onboard-plan",
            "podcast",
            "--prompt",
            "solo voice memo recent commits 5 min",
            "--repo-root",
            str(repo_dir),
            "--json",
        )
        assert plan_out["needs_onboarding"] is True
        assert "host_count" in plan_out["skipped_keys"]

        # set + get + show + reset
        set_out = run_cli(
            "set",
            "podcast",
            "--scope",
            "repo",
            "--key",
            "tone",
            "--value",
            "executive_brief",
            "--mark-onboarded",
            "--repo-root",
            str(repo_dir),
            "--json",
        )
        assert set_out["onboarded"] is True

        get_out = run_cli("get", "podcast", "--repo-root", str(repo_dir), "--json")
        assert get_out["effective_config"]["tone"] == "executive_brief"
        assert get_out["sources"]["tone"] == "repo"

        show_out = run_cli("show", "--repo-root", str(repo_dir), "--json")
        assert "podcast" in show_out
        assert len(show_out) >= 10

        reset_out = run_cli("reset", "podcast", "--scope", "repo", "--repo-root", str(repo_dir), "--json")
        assert reset_out["removed_from"] == ["repo"]
