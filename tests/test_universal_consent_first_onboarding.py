"""Behavioral contract tests for universal consent-first disabled-organ discovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from fractalpus.onboarding import (
    CONSENT_STATES,
    ORGAN_IDS,
    SCHEMA_VERSION,
    USER_CONFIG_SECTION,
    discover_organs,
    evaluate_session_start_consent,
    load_consent_decisions,
    record_consent_decision,
    record_consent_decisions,
)


def _init_clean_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# downstream fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=str(repo_dir),
        check=True,
    )


def _git_status_porcelain(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@pytest.mark.parametrize("harness", ["antigravity", "codex", "claude_code"])
def test_session1_surfaces_unconfigured_organs_and_leaves_repo_clean(
    tmp_path: Path,
    harness: str,
) -> None:
    repo = tmp_path / "downstream-repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    payload = evaluate_session_start_consent(
        repo,
        harness=harness,
        user_config_path=user_cfg,
        env={},
    )

    assert payload.schema_version == SCHEMA_VERSION
    assert payload.harness == harness
    assert payload.should_prompt is True

    pending_ids = {organ.organ_id for organ in payload.pending_organs}
    assert {
        "openrouter_s2_floor",
        "hosted_jev_s1",
        "peer_reviewer_codex",
        "native_blood_hooks",
        "cross_project_federation",
    }.issubset(pending_ids)
    # Without local chat logs, brownfield_intent_recovery stays silent.
    assert "brownfield_intent_recovery" not in pending_ids

    assert f"harness={harness}" in payload.prompt_text
    assert "Benefit:" in payload.prompt_text
    assert "Cost:" in payload.prompt_text
    assert _git_status_porcelain(repo) == ""
    assert not user_cfg.exists()


def test_session2_is_100_percent_silent_after_persisted_decisions(tmp_path: Path) -> None:
    repo = tmp_path / "downstream-repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(json.dumps({"existing_key": "keep-me"}), encoding="utf-8")

    first = evaluate_session_start_consent(
        repo,
        harness="antigravity",
        user_config_path=user_cfg,
        env={},
    )
    assert first.should_prompt is True

    decisions = {
        organ.organ_id: ("granted" if idx % 2 == 0 else "declined")
        for idx, organ in enumerate(first.pending_organs)
    }
    record_consent_decisions(
        decisions,
        user_config_path=user_cfg,
        actor="user",
        harness="antigravity",
        repo_root=repo,
    )

    persisted_raw = json.loads(user_cfg.read_text(encoding="utf-8"))
    assert persisted_raw["existing_key"] == "keep-me"
    assert persisted_raw[USER_CONFIG_SECTION]["schema_version"] == SCHEMA_VERSION
    for organ_id, state in decisions.items():
        assert persisted_raw[USER_CONFIG_SECTION]["decisions"][organ_id]["state"] == state
        assert state in CONSENT_STATES

    second_ag = evaluate_session_start_consent(
        repo,
        harness="antigravity",
        user_config_path=user_cfg,
        env={},
    )
    second_codex = evaluate_session_start_consent(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={},
    )
    assert second_ag.should_prompt is False
    assert second_ag.pending_organs == ()
    assert second_ag.prompt_text == ""
    assert second_codex.should_prompt is False
    assert second_codex.pending_organs == ()
    assert set(decisions.keys()).issubset(set(second_codex.already_decided_organs))
    assert _git_status_porcelain(repo) == ""


def test_refuses_to_persist_consent_inside_repo_root(tmp_path: Path) -> None:
    repo = tmp_path / "downstream-repo"
    _init_clean_git_repo(repo)
    in_repo_cfg = repo / ".ops" / "config.json"

    with pytest.raises(ValueError, match="repo_root"):
        record_consent_decision(
            "native_blood_hooks",
            "granted",
            user_config_path=in_repo_cfg,
            repo_root=repo,
        )
    assert not in_repo_cfg.exists()
    assert _git_status_porcelain(repo) == ""


def test_brownfield_intent_recovery_surfaces_only_when_local_chat_logs_exist(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "brownfield-repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    base_decisions = {oid: "declined" for oid in ORGAN_IDS if oid != "brownfield_intent_recovery"}
    record_consent_decisions(base_decisions, user_config_path=user_cfg, harness="codex")

    before_logs = evaluate_session_start_consent(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={},
    )
    assert before_logs.should_prompt is False

    chat_dir = repo / ".codex" / "sessions"
    chat_dir.mkdir(parents=True)
    (chat_dir / "session-1.jsonl").write_text("{}\n", encoding="utf-8")

    after_logs = evaluate_session_start_consent(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={},
    )
    assert after_logs.should_prompt is True
    assert [o.organ_id for o in after_logs.pending_organs] == ["brownfield_intent_recovery"]

    record_consent_decision(
        "brownfield_intent_recovery",
        "granted",
        user_config_path=user_cfg,
        harness="codex",
    )
    loaded = load_consent_decisions(user_config_path=user_cfg)
    assert loaded["brownfield_intent_recovery"].state == "granted"

    after_answer = evaluate_session_start_consent(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={},
    )
    assert after_answer.should_prompt is False


def test_configured_organs_airgap_and_secret_non_leakage_in_populated_prompt(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "configured-repo"
    _init_clean_git_repo(repo)
    ops_dir = repo / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "privacy": {"airgap_mode": True},
                "models": {"peer_sniper_enabled": True},
                "hooks": {"native_blood": True},
                "autopilot": {"enabled": True},
                "ghost_hands": {"enabled": True},
                "smartscripts": {"enabled": True},
                "release_train": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    or_placeholder = "sk-" + "or-v1-" + "test-placeholder"
    jev_placeholder = "jev-" + "test-placeholder"
    configured_payload = evaluate_session_start_consent(
        repo,
        harness="antigravity",
        user_config_path=user_cfg,
        env={
            "OPENROUTER_API_KEY": or_placeholder,
            "JEV_API_KEY": jev_placeholder,
        },
    )
    assert configured_payload.should_prompt is False
    assert configured_payload.pending_organs == ()

    # Missing keyfile must NOT count as configured; sentinel secret must not leak in populated prompt.
    missing_keyfile = tmp_path / "does-not-exist.key"
    populated = evaluate_session_start_consent(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={
            "OPENROUTER_API_KEY_FILE": str(missing_keyfile),
            "JEV_API_KEY": jev_placeholder,
        },
    )
    assert populated.should_prompt is True
    assert [o.organ_id for o in populated.pending_organs] == ["openrouter_s2_floor"]
    serialized = json.dumps(populated.to_dict())
    assert jev_placeholder not in serialized
    assert str(missing_keyfile) not in serialized


def test_corrupt_user_config_and_malformed_nested_state_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)

    for bad_content in (
        "{not-valid-json",
        json.dumps({USER_CONFIG_SECTION: []}),
        json.dumps({USER_CONFIG_SECTION: {"decisions": []}}),
    ):
        user_cfg.write_text(bad_content, encoding="utf-8")
        payload = evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
        assert payload.should_prompt is False
        assert user_cfg.read_text(encoding="utf-8") == bad_content
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            record_consent_decision("native_blood_hooks", "granted", user_config_path=user_cfg)


def test_corrupt_repo_config_and_list_federation_state_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_git_repo(repo)
    ops_dir = repo / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text("{corrupt", encoding="utf-8")
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    statuses = {s.organ_id: s for s in discover_organs(repo, user_config_path=user_cfg, env={})}
    assert statuses["cross_project_federation"].eligible is False
    assert statuses["cross_project_federation"].reason == "repo_config_corrupt"

    # List-valued federation.consent_state must not raise TypeError.
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"federation": {"consent_state": ["granted"]}}),
        encoding="utf-8",
    )
    statuses_bad_fed = {s.organ_id: s for s in discover_organs(repo, user_config_path=user_cfg, env={})}
    assert statuses_bad_fed["cross_project_federation"].configured is False


def test_concurrent_record_consent_decisions_preserve_all_updates(tmp_path: Path) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    def _write(organ_id: str) -> None:
        record_consent_decision(organ_id, "granted", user_config_path=user_cfg)

    with ThreadPoolExecutor(max_workers=len(ORGAN_IDS)) as pool:
        list(pool.map(_write, ORGAN_IDS))

    loaded = load_consent_decisions(user_config_path=user_cfg)
    assert all(organ_id in loaded for organ_id in ORGAN_IDS)
    assert all(loaded[organ_id].state == "granted" for organ_id in ORGAN_IDS)


def test_atomic_write_cleans_up_temp_file_on_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    def _boom(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        record_consent_decision("native_blood_hooks", "granted", user_config_path=user_cfg)

    assert not user_cfg.exists()
    leftover_tmps = list(user_cfg.parent.glob("*.tmp"))
    assert leftover_tmps == []


def test_invalid_organ_or_state_rejected(tmp_path: Path) -> None:
    user_cfg = tmp_path / "config.json"
    with pytest.raises(ValueError, match="Unknown organ_id"):
        record_consent_decision("nonexistent_organ", "granted", user_config_path=user_cfg)
    with pytest.raises(ValueError, match="Invalid consent state"):
        record_consent_decision("native_blood_hooks", "maybe", user_config_path=user_cfg)


def test_evaluate_session_start_consent_warm_p95_under_5ms(tmp_path: Path) -> None:
    repo = tmp_path / "perf-repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    # Warm filesystem & module import once.
    evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
    samples_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    samples_ms.sort()
    p95_ms = samples_ms[int(0.95 * (len(samples_ms) - 1))]
    assert p95_ms < 5.0


def test_live_cli_consent_onboarding_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise the live ``fractalpus.commands`` / ``fractalpus consent-onboarding`` entrypoint."""
    from fractalpus.cli import main as cli_main
    from fractalpus.commands import discover_commands

    specs = discover_commands()
    assert "consent-onboarding" in specs

    repo = tmp_path / "cli-repo"
    _init_clean_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    rc_prompt = cli_main(
        [
            "consent-onboarding",
            "prompt",
            "--repo-root",
            str(repo),
            "--harness",
            "codex",
            "--user-config",
            str(user_cfg),
            "--json",
        ]
    )
    assert rc_prompt == 0
    prompt_data = json.loads(capsys.readouterr().out)
    assert prompt_data["harness"] == "codex"
    assert prompt_data["should_prompt"] is True
    assert prompt_data["pending_organs"]

    rc_record = cli_main(
        [
            "consent-onboarding",
            "record",
            "--organ",
            "native_blood_hooks",
            "--state",
            "granted",
            "--repo-root",
            str(repo),
            "--harness",
            "codex",
            "--user-config",
            str(user_cfg),
            "--json",
        ]
    )
    assert rc_record == 0
    record_data = json.loads(capsys.readouterr().out)
    assert record_data["organ_id"] == "native_blood_hooks"
    assert record_data["state"] == "granted"

    rc_status = cli_main(
        [
            "consent-onboarding",
            "status",
            "--repo-root",
            str(repo),
            "--harness",
            "codex",
            "--user-config",
            str(user_cfg),
            "--json",
        ]
    )
    assert rc_status == 0
    status_items = json.loads(capsys.readouterr().out)
    by_id = {item["organ_id"]: item for item in status_items}
    assert by_id["native_blood_hooks"]["consent_state"] == "granted"
    assert _git_status_porcelain(repo) == ""
