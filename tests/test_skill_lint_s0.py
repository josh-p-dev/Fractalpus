"""Tests for native skill_lint_s0 bridge and organ probe."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.organ_probes import OrganProbeContext, discover_organ_probes
from fractalpus.organ_probes.skill_lint_probe import (
    audit_skill_lint_s0,
    dogfood_skill_lint_s0,
)
from fractalpus.skills_mesh.native_lint_bridge import (
    RULE_DESCRIPTION_FIRST_SENTENCE_TOO_LONG,
    RULE_DESCRIPTION_LEADING_BRAND,
    RULE_DESCRIPTION_MISSING_END_TAG,
    RULE_DUAL_SURFACE_BARE_SLASH,
    RULE_MAXX_SPELLING_COMPLIANCE,
    lint_skill_content,
    lint_skill_files,
    lint_skills_dir,
    resolve_skill_lint_s0_binary,
)

COMPLIANT_SKILL = (
    "---\n"
    "name: demo-skill\n"
    "description: Audit repo health quickly. Returns pass or fail receipts. (Fractalpus)\n"
    "---\n\n"
    "# Demo Skill\n\n"
    "Run [Status](slashCommand;status) for a live snapshot with max throughput and maximum safety.\n"
    "Prefer ambitionmaxx over shortcuts.\n"
)


def test_compliant_skill_passes() -> None:
    res = lint_skill_content(COMPLIANT_SKILL, path="demo/SKILL.md", force_python=True)
    assert res["ok"] is True
    assert res["violations"] == []
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "force_python"


def test_disable_slash_command_exempts_bare_slash() -> None:
    content = (
        "---\n"
        "name: exempt-skill\n"
        "description: Explain legacy slash syntax. (Fractalpus)\n"
        "disable-slash-command: true\n"
        "---\n\n"
        "Legacy users sometimes type /status directly.\n"
    )
    res = lint_skill_content(content, path="exempt/SKILL.md", force_python=True)
    assert res["ok"] is True
    assert res["violations"] == []


def test_rule_description_leading_brand() -> None:
    content = (
        "---\n"
        "name: brand-first\n"
        "description: Fractalpus audits repos fast. (Fractalpus)\n"
        "---\n\n"
        "Body.\n"
    )
    res = lint_skill_content(content, force_python=True)
    rules = {v["rule"] for v in res["violations"]}
    assert RULE_DESCRIPTION_LEADING_BRAND in rules
    assert res["ok"] is False


def test_rule_description_first_sentence_too_long() -> None:
    long_sentence = (
        "Perform an extremely comprehensive multi-stage verification sweep across every single "
        "subsystem in the repository."
    )
    assert len(long_sentence) > 80
    content = (
        "---\n"
        "name: long-desc\n"
        f"description: {long_sentence} (Fractalpus)\n"
        "---\n\n"
        "Body.\n"
    )
    res = lint_skill_content(content, force_python=True)
    rules = {v["rule"] for v in res["violations"]}
    assert RULE_DESCRIPTION_FIRST_SENTENCE_TOO_LONG in rules


def test_rule_description_missing_end_tag() -> None:
    content = (
        "---\n"
        "name: no-tag\n"
        "description: Audit repo health quickly.\n"
        "---\n\n"
        "Body.\n"
    )
    res = lint_skill_content(content, force_python=True)
    rules = {v["rule"] for v in res["violations"]}
    assert RULE_DESCRIPTION_MISSING_END_TAG in rules


def test_rule_dual_surface_bare_slash_and_ignores() -> None:
    content = (
        "---\n"
        "name: slash-check\n"
        "description: Check slash command linting. (Fractalpus)\n"
        "---\n\n"
        "Allowed inline `/status` and link [Status](slashCommand;status) and https://example.com/status.\n"
        "```bash\n"
        "/inside-fence\n"
        "```\n"
        "Forbidden bare /status in prose.\n"
    )
    res = lint_skill_content(content, force_python=True)
    slash_violations = [v for v in res["violations"] if v["rule"] == RULE_DUAL_SURFACE_BARE_SLASH]
    assert len(slash_violations) == 1
    assert "/status" in slash_violations[0]["message"]
    assert res["fenced_blocks_skipped"] == 1


def test_rule_maxx_spelling_compliance() -> None:
    content = (
        "---\n"
        "name: maxx-check\n"
        "description: Check maxx spelling rules. (Fractalpus)\n"
        "---\n\n"
        "Keep max capacity and maximum clarity.\n"
        "Avoid ambition-maxx, ambition-max, and ambitionmax.\n"
    )
    res = lint_skill_content(content, force_python=True)
    maxx_violations = [v for v in res["violations"] if v["rule"] == RULE_MAXX_SPELLING_COMPLIANCE]
    assert len(maxx_violations) == 3
    joined = " ".join(v["message"] for v in maxx_violations)
    assert "ambition-maxx" in joined
    assert "ambition-max" in joined
    assert "ambitionmax" in joined


def test_lint_skill_files_and_dir(tmp_path: Path) -> None:
    good = tmp_path / "good" / "SKILL.md"
    good.parent.mkdir(parents=True)
    good.write_text(COMPLIANT_SKILL, encoding="utf-8")

    bad = tmp_path / "bad" / "SKILL.md"
    bad.parent.mkdir(parents=True)
    bad.write_text("---\nname: bad\ndescription: Fractalpus brand\n---\n\n/oops\n", encoding="utf-8")

    files_report = lint_skill_files([good, bad], force_python=True)
    assert files_report["files_checked"] == 2
    assert files_report["ok"] is False
    assert len(files_report["violations"]) >= 2

    dir_report = lint_skills_dir(tmp_path, force_python=True)
    assert dir_report["files_checked"] == 2
    assert dir_report["ok"] is False


def test_native_vs_python_parity() -> None:
    binary = resolve_skill_lint_s0_binary()
    if binary is None:
        pytest.skip("skill_lint_s0 native binary not yet built in this workspace")

    py_res = lint_skill_content(COMPLIANT_SKILL, path="demo/SKILL.md", force_python=True)
    native_res = lint_skill_content(COMPLIANT_SKILL, path="demo/SKILL.md", binary_path=binary)
    assert native_res["used_native"] is True
    assert native_res["backend"] == "native_blood_s0"
    assert native_res["ok"] == py_res["ok"]
    assert {v["rule"] for v in native_res["violations"]} == {v["rule"] for v in py_res["violations"]}


def test_organ_probe_discovery_audit_and_dogfood(tmp_path: Path) -> None:
    records = discover_organ_probes()
    matches = [r for r in records if r["id"] == "skill_lint_s0"]
    assert len(matches) == 1
    spec = matches[0]
    assert callable(spec["audit_fn"])
    assert callable(spec["dogfood_fn"])

    skill_file = tmp_path / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(COMPLIANT_SKILL, encoding="utf-8")

    package_root = Path(__file__).resolve().parents[1]
    ctx = OrganProbeContext(
        spec=spec,
        repo_root=tmp_path,
        package_root=package_root,
        shipped_cfg={},
        active_cfg={},
        init_res={"ok": True},
        has_prior_waves=False,
    )
    audit_res = audit_skill_lint_s0(ctx)
    assert audit_res["id"] == "skill_lint_s0"
    assert audit_res["levels"]["l1_config_default_on"]["status"] == "pass"
    assert audit_res["levels"]["l2_zero_flag_runtime"]["status"] == "pass"
    assert audit_res["levels"]["l4_ops_receipts"]["status"] == "pass"

    dogfood_res = dogfood_skill_lint_s0(tmp_path, package_root, {})
    assert dogfood_res["ok"] is True
    assert dogfood_res["evidence"]["files_checked"] >= 1
    assert dogfood_res["evidence"]["negative_caught"] is True
