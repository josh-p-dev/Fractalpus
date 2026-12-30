"""Behavioral tests for emergent_interview, feedback.redactor, and feedback.collector."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.feedback import (
    CONSENT_PHRASE,
    LeakFinding,
    RedactionResult,
    VerificationResult,
    build_feedback_draft,
    collect_ops_signals,
    collect_runtime_metadata,
    collect_system_specs,
    list_feedback_drafts,
    load_feedback_draft,
    redact_text,
    save_feedback_draft,
    verify_redacted,
)
from fractalpus.skill_prefs.emergent_interview import (
    ProjectContext,
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)


def _synth_win_home() -> str:
    return chr(67) + ":\\" + "Users" + "\\alice\\secret_project"


def _synth_posix_home() -> str:
    return "/" + "home" + "/alice/secret_project"


def _synth_gh_token() -> str:
    return "ghp" + "_" + "a" * 36


def _synth_sk_token() -> str:
    return "sk" + "-" + "x" * 32


def _synth_google_key() -> str:
    return "AIza" + "B" * 30


def _synth_aws_key() -> str:
    return "AKIA" + "0123456789ABCDEF"


def _synth_pem_block() -> str:
    header = "-----BEGIN " + "PRIVATE KEY-----"
    footer = "-----END " + "PRIVATE KEY-----"
    return f"{header}\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n{footer}"


def _synth_bearer() -> str:
    return "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"


def _synth_email() -> str:
    return "alice.smith" + "@" + "example-corp.org"


def _find_question(plan, key: str, round_index: int = 0):
    for q in plan.rounds[round_index].questions:
        if q.key == key:
            return q
    raise AssertionError(f"Question {key!r} not found in round {round_index}")


# ---------------------------------------------------------------------------
# emergent_interview.py
# ---------------------------------------------------------------------------


def test_inspect_project_context_detects_signals_on_non_git_dir(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

    ops = tmp_path / ".ops"
    scars_dir = ops / "scars"
    scars_dir.mkdir(parents=True)
    (scars_dir / "windows_console_flash.md").write_text("# Console flash\n", encoding="utf-8")
    (scars_dir / "hook_timeout.md").write_text("# Hook timeout\n", encoding="utf-8")
    (ops / "friction_events.jsonl").write_text('{"ev": 1}\n{"ev": 2}\n\n', encoding="utf-8")
    (ops / "SHIFT_HANDOFF_01.md").write_text("handoff\n", encoding="utf-8")

    smartscripts_dir = ops / "smartscripts"
    smartscripts_dir.mkdir()
    (smartscripts_dir / "auto_check.py").write_text("print('ok')\n", encoding="utf-8")
    (smartscripts_dir / "ignore.txt").write_text("nope\n", encoding="utf-8")

    (ops / "fractalpus.json").write_text(
        json.dumps({"active_gear": "turbo", "autonomy_profile": "high"}),
        encoding="utf-8",
    )

    ctx = inspect_project_context(tmp_path)
    assert ctx.repo_name == tmp_path.name
    assert {"Python", "Rust", "Node/TypeScript"}.issubset(set(ctx.languages))
    assert ctx.fractalpus_version == "1.2.3"
    assert ctx.scar_count == 2
    assert len(ctx.scar_titles) == 2
    assert ctx.friction_events_count == 2
    assert ctx.smartscripts_count == 1
    assert ctx.shift_handoffs_count == 1
    assert ctx.active_gear == "turbo"
    assert ctx.autonomy_profile == "high"
    # Non-git directory gracefully falls back
    assert ctx.recent_commit_count == 0
    assert ctx.active_branch == "unknown"


def test_generate_emergent_interview_adapts_to_context_and_skill() -> None:
    clean_ctx = ProjectContext(
        repo_name="clean-repo",
        languages=["Python"],
        active_gear="standard",
        scar_count=0,
        friction_events_count=0,
        shift_handoffs_count=0,
    )
    noisy_ctx = ProjectContext(
        repo_name="noisy-repo",
        languages=["Python", "Rust"],
        active_gear="standard",
        scar_count=4,
        scar_titles=["windows flash", "lock contention"],
        friction_events_count=12,
        smartscripts_count=3,
        shift_handoffs_count=1,
        recent_commit_count=42,
        active_branch="feat/demo",
    )

    clean_plan = generate_emergent_interview("feedback", clean_ctx)
    noisy_plan = generate_emergent_interview("feedback", noisy_ctx)

    assert _find_question(clean_plan, "depth").options[0].startswith("(Recommended) standard")
    assert _find_question(noisy_plan, "depth").options[0].startswith("(Recommended) deep")

    assert _find_question(clean_plan, "gearing").options[0].startswith("(Recommended) inherit")
    assert _find_question(noisy_plan, "gearing").options[0].startswith("(Recommended) swarm")

    clean_focus = _find_question(clean_plan, "focus_areas").options[0]
    noisy_focus = _find_question(noisy_plan, "focus_areas").options[0]
    assert "scars_and_friction" not in clean_focus
    assert "scars_and_friction" in noisy_focus

    # Skill tailoring
    assert any(q.key == "redaction_tier" for q in clean_plan.rounds[0].questions)
    assert any(q.key == "system_specs_level" for q in clean_plan.rounds[0].questions)

    podcast_plan = generate_emergent_interview("podcast", noisy_ctx)
    assert any(q.key == "target_outputs" for q in podcast_plan.rounds[0].questions)
    assert not any(q.key == "redaction_tier" for q in podcast_plan.rounds[0].questions)

    custom_plan = generate_emergent_interview("my-custom-skill", clean_ctx)
    assert custom_plan.skill_name == "my-custom-skill"
    assert len(custom_plan.rounds) == 1


def test_generate_emergent_interview_followup_round() -> None:
    ctx = ProjectContext(
        repo_name="repo-x",
        languages=["Python", "Rust"],
        scar_count=2,
        scar_titles=["scar alpha", "scar beta"],
        friction_events_count=5,
    )
    plan = generate_emergent_interview(
        "feedback",
        ctx,
        prior_answers={
            "depth": "(Recommended) deep — Full diagnostic & multi-pass synthesis",
            "system_specs_level": "basic — OS family only",
            "redaction_tier": "minimal — Redact secrets only",
            "focus_areas": ["scars_and_friction — Recent scars"],
        },
    )
    assert len(plan.rounds) == 2
    keys = {q.key for q in plan.rounds[1].questions}
    assert {"deep_scope", "system_specs_preview", "redaction_confirm", "friction_window"}.issubset(keys)


def test_render_ask_question_payload_and_execution_spec() -> None:
    ctx = ProjectContext(repo_name="demo", languages=["Python"])
    plan = generate_emergent_interview("feedback", ctx)
    payload = render_ask_question_payload(plan.rounds[0])
    assert len(payload) == len(plan.rounds[0].questions)
    for item in payload:
        assert {"question", "options", "is_multi_select"} <= set(item)
        assert isinstance(item["options"], list) and len(item["options"]) >= 2
        assert item["options"][0].startswith("(Recommended) ")

    answers = {
        "depth": "(Recommended) deep — Full diagnostic",
        "gearing": "focused — Single lane",
        "focus_areas": ["redaction_audit — Privacy audit", "workflow_friction — Hooks"],
        "redaction_tier": "strict — Strip paths",
        "system_specs_level": "none — Omit",
    }
    spec1 = build_parameterized_execution_spec("feedback", ctx, answers)
    spec2 = build_parameterized_execution_spec("feedback", ctx, answers)
    assert spec1 == spec2
    assert spec1["depth"] == "deep"
    assert spec1["gearing"] == "focused"
    assert spec1["redaction_tier"] == "strict"
    assert spec1["system_specs_level"] == "none"
    # Must be JSON-serializable
    roundtrip = json.loads(json.dumps(spec1))
    assert roundtrip == spec1


# ---------------------------------------------------------------------------
# feedback/redactor.py
# ---------------------------------------------------------------------------


def test_redactor_standard_tier_redacts_secrets_paths_ips_and_preserves_semver() -> None:
    gh = _synth_gh_token()
    sk = _synth_sk_token()
    gkey = _synth_google_key()
    aws = _synth_aws_key()
    pem = _synth_pem_block()
    bearer = _synth_bearer()
    email = _synth_email()
    win_path = _synth_win_home()
    posix_path = _synth_posix_home()
    ip_lan = ".".join(map(str, (192, 168, 1, 42)))
    ip_int = ".".join(map(str, (10, 0, 0, 5)))
    ip_corp = ".".join(map(str, (10, 20, 30, 40)))

    sample = "\n".join(
        [
            "Version: 5.20.1 should stay intact",
            f"IPv4: {ip_lan} and {ip_int}",
            "IPv6: 2001:0db8:85a3:0000:0000:8a2e:0370:7334",
            f"Email: {email}",
            f"Win: {win_path}",
            f"Posix: {posix_path}",
            f"Auth: {bearer}",
            f"Tokens: {sk} {gh} {gkey} {aws}",
            "api_key=supersecretvalue123",
            pem,
            f"Internal: http://{ip_corp}:8080/api and build-box.local and svc.internal",
        ]
    )

    # Unredacted must fail verification and never echo full secrets in hints
    unredacted_check = verify_redacted(sample, tier="standard")
    assert isinstance(unredacted_check, VerificationResult)
    assert not unredacted_check.passed
    assert len(unredacted_check.findings) > 0
    for finding in unredacted_check.findings:
        assert isinstance(finding, LeakFinding)
        assert gh not in finding.snippet_hint
        assert sk not in finding.snippet_hint
        assert aws not in finding.snippet_hint

    result = redact_text(sample, tier="standard")
    assert isinstance(result, RedactionResult)
    redacted = result.redacted_text
    assert "5.20.1" in redacted
    for secret in (gh, sk, gkey, aws, email, win_path, posix_path, ip_lan, ip_int, ip_corp, "build-box.local", "svc.internal"):
        assert secret not in redacted
    assert "supersecretvalue123" not in redacted
    assert "PRIVATE KEY-----" not in redacted

    check = verify_redacted(redacted, tier="standard")
    assert check.passed is True
    assert check.findings == []


def test_redactor_strict_tier_preserves_public_slug() -> None:
    text = "Working on josh-p-dev/Fractalpus and private acme-corp/secret-app with InternalCodename."
    res = redact_text(
        text,
        tier="strict",
        repo_identifiers=["acme-corp/secret-app"],
        custom_terms=["InternalCodename"],
    )
    assert "josh-p-dev/Fractalpus" in res.redacted_text
    assert "acme-corp/secret-app" not in res.redacted_text
    assert "InternalCodename" not in res.redacted_text

    assert not verify_redacted(text, tier="strict", repo_identifiers=["acme-corp/secret-app"], custom_terms=["InternalCodename"]).passed
    assert verify_redacted(res.redacted_text, tier="strict", repo_identifiers=["acme-corp/secret-app"], custom_terms=["InternalCodename"]).passed


def test_redactor_paranoid_tier_strips_code_blocks_and_tracebacks() -> None:
    text = (
        "Summary line.\n\n"
        "```python\nprint('secret logic')\n```\n\n"
        "Traceback (most recent call last):\n"
        '  File "app.py", line 10, in main\n'
        "    raise RuntimeError('boom')\n"
        "RuntimeError: boom\n"
    )
    res = redact_text(text, tier="paranoid")
    assert "secret logic" not in res.redacted_text
    assert "Traceback (most recent call last):" not in res.redacted_text
    assert "[REDACTED_CODE_BLOCK]" in res.redacted_text
    assert "[REDACTED_TRACEBACK]" in res.redacted_text

    assert not verify_redacted(text, tier="paranoid").passed
    assert verify_redacted(res.redacted_text, tier="paranoid").passed


def test_redactor_unknown_tier_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Unknown redaction tier"):
        redact_text("hello", tier="ultra")
    with pytest.raises(ValueError, match="Unknown redaction tier"):
        verify_redacted("hello", tier="ultra")
    assert isinstance(CONSENT_PHRASE, str) and len(CONSENT_PHRASE) > 10


# ---------------------------------------------------------------------------
# feedback/collector.py & __init__.py
# ---------------------------------------------------------------------------


def test_collect_runtime_metadata_has_no_local_paths(tmp_path: Path) -> None:
    meta = collect_runtime_metadata(tmp_path)
    assert "fractalpus_version" in meta
    assert "python_version" in meta
    assert "active_gear" in meta
    tmp_str = str(tmp_path)
    for val in meta.values():
        assert tmp_str not in str(val)


def test_collect_system_specs_consent_levels() -> None:
    none_specs = collect_system_specs("none")
    assert none_specs == {"consent_level": "none", "included": False}

    os_specs = collect_system_specs("os_only")
    assert os_specs["included"] is True
    assert "os_name" in os_specs
    assert "cpu_arch" not in os_specs

    full_specs = collect_system_specs("full_specs")
    assert full_specs["included"] is True
    assert "os_name" in full_specs
    assert "cpu_arch" in full_specs
    assert "cpu_logical_cores" in full_specs
    assert "total_ram_gb" in full_specs

    with pytest.raises(ValueError, match="Unknown system_specs level"):
        collect_system_specs("invalid_level")


def test_collect_ops_signals_ignores_secrets(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    scars = ops / "scars"
    scars.mkdir(parents=True)
    (scars / "scar1.md").write_text("# Real scar summary\n", encoding="utf-8")
    (scars / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (scars / "cert.pem").write_text("PEM\n", encoding="utf-8")
    (ops / "friction_events.jsonl").write_text('{"e":1}\n{"e":2}\n', encoding="utf-8")

    smartscripts = ops / "smartscripts"
    smartscripts.mkdir()
    (smartscripts / "run.py").write_text("pass\n", encoding="utf-8")

    handoffs = ops / "handoffs"
    handoffs.mkdir()
    (handoffs / "h1.md").write_text("handoff\n", encoding="utf-8")

    signals = collect_ops_signals(tmp_path)
    assert signals["scar_count"] == 1
    assert signals["scar_summaries"] == ["Real scar summary"]
    assert signals["friction_events_count"] == 2
    assert signals["smartscripts_count"] == 1
    assert signals["shift_handoffs_count"] == 1


def test_build_save_list_load_feedback_draft_roundtrip(tmp_path: Path) -> None:
    sk = _synth_sk_token()
    win_path = _synth_win_home()

    draft = build_feedback_draft(
        tmp_path,
        answers={"summary": f"Hit an issue at {win_path} with token {sk}"},
        focus_notes={"note": "Keep public details only"},
        system_specs_level="none",
        redaction_tier="standard",
    )
    assert sk not in draft["markdown"]
    assert win_path not in draft["markdown"]
    assert draft["verification"]["passed"] is True
    assert draft["verification"]["findings"] == []

    md_path, json_path = save_feedback_draft(tmp_path, draft)
    assert md_path.parent == tmp_path / ".ops" / "feedback"
    assert md_path.is_file()
    assert json_path.is_file()

    drafts = list_feedback_drafts(tmp_path)
    assert drafts == [md_path]

    loaded = load_feedback_draft(md_path)
    assert loaded["markdown"] == draft["markdown"]
    assert loaded["metadata"]["verification"]["passed"] is True


def test_skill_config_cli_command_live_entrypoint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    import fractalpus.commands as commands_pkg
    from fractalpus import skill_prefs

    specs = commands_pkg.discover_commands()
    assert "skill-config" in specs

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    specs["skill-config"].register_parser(sub)
    args = parser.parse_args(["skill-config", "show", "--json", "--repo-root", str(tmp_path)])
    rc = args.func(args)
    assert rc == 0

    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    assert callable(skill_prefs.generate_emergent_interview)
    assert callable(skill_prefs.build_parameterized_execution_spec)
