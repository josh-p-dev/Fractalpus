"""Adversarial falsification tests for CE-3 (#8355): pytest .ops isolation & skill lint."""

from __future__ import annotations

import json
import pathlib
import tempfile

from fractalpus.bus_cells import _deps
from fractalpus.quality.skill_lint_remediator import (
    remediate_description,
    remediate_skill_content,
    remediate_skill_file,
    remediate_skills_dir,
)
from fractalpus.skills_mesh.native_lint_bridge import (
    lint_skill_content,
    lint_skills_dir,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_record_degraded_organ_implicit_ops_redirects_to_temp_sink(monkeypatch, tmp_path: pathlib.Path) -> None:
    """Implicit ops_dir=None under pytest must never touch repo .ops/degraded_organs.jsonl."""
    repo_ops = _deps._REPO_ROOT / ".ops"
    repo_jsonl = repo_ops / "degraded_organs.jsonl"
    before_bytes = repo_jsonl.read_bytes() if repo_jsonl.is_file() else None

    fake_temp = tmp_path / "isolated_tmp"
    fake_temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_ce3::implicit")

    marker = "ce3-implicit-isolation-marker"
    _deps.record_degraded_organ("ce3_test_organ", marker, context="unit", ops_dir=None, emit_stderr=False)

    after_bytes = repo_jsonl.read_bytes() if repo_jsonl.is_file() else None
    assert after_bytes == before_bytes

    sink = _deps._get_pytest_degraded_sink()
    assert sink.is_file()
    rows = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("error") == marker and r.get("organ") == "ce3_test_organ" for r in rows)


def test_record_degraded_organ_explicit_repo_ops_redirects_to_temp_sink(
    monkeypatch, tmp_path: pathlib.Path
) -> None:
    """Explicit ops_dir inside live repo root under pytest must redirect to isolated temp sink."""
    repo_ops = _deps._REPO_ROOT / ".ops"
    repo_ops.mkdir(parents=True, exist_ok=True)
    repo_jsonl = repo_ops / "degraded_organs.jsonl"
    existed_before = repo_jsonl.is_file()
    before_bytes = repo_jsonl.read_bytes() if existed_before else None

    fake_temp = tmp_path / "isolated_tmp"
    fake_temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_ce3::explicit_repo")

    marker = "ce3-explicit-repo-isolation-marker"
    _deps.record_degraded_organ("ce3_test_organ", marker, context="unit", ops_dir=repo_ops, emit_stderr=False)

    if existed_before:
        assert repo_jsonl.read_bytes() == before_bytes
    else:
        assert not repo_jsonl.exists()

    sink = _deps._get_pytest_degraded_sink()
    assert sink.is_file()
    rows = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("error") == marker and r.get("organ") == "ce3_test_organ" for r in rows)


def test_record_degraded_organ_explicit_tmp_path_is_honored(monkeypatch, tmp_path: pathlib.Path) -> None:
    """Explicit tmp_path / .ops target must still receive the JSONL entry under pytest."""
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_ce3::explicit_tmp")
    target_ops = tmp_path / ".ops"
    target_ops.mkdir()
    marker = "ce3-explicit-tmp-marker"

    _deps.record_degraded_organ("ce3_tmp_organ", marker, context="unit", ops_dir=target_ops, emit_stderr=False)

    target_jsonl = target_ops / "degraded_organs.jsonl"
    assert target_jsonl.is_file()
    rows = [json.loads(line) for line in target_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["organ"] == "ce3_tmp_organ"
    assert rows[0]["error"] == marker


def test_repo_skills_dir_has_zero_lint_violations() -> None:
    """All tracked skills/*/SKILL.md files must pass skill_lint_s0 with 0 violations."""
    report = lint_skills_dir(REPO_ROOT / "skills")
    assert report["files_checked"] > 0
    assert report["violations"] == []
    assert report["ok"] is True


def test_remediate_description_splits_long_strips_brand_and_tags() -> None:
    """Remediator strips leading brand, splits first sentence <= 80 chars, and adds end tag."""
    raw = (
        "Fractalpus orchestrates complex multi-subsystem engineering workflows with "
        "parallel read-only scouts, adversarial falsification checks, and deterministic receipts."
    )
    fixed = remediate_description(raw)
    assert not fixed.lower().startswith("fractalpus")
    assert fixed.endswith("(Fractalpus)")
    first = fixed.split(". ", 1)[0] + "."
    assert len(first) <= 80
    assert "deterministic receipts" in fixed


def test_remediate_skill_content_preserves_body_and_is_idempotent() -> None:
    """Remediating a violating SKILL.md fixes lint, preserves body verbatim, and is idempotent."""
    body = "\n# Synthetic Skill\n\nDetailed instructions stay intact.\n"
    content = (
        "---\n"
        "name: synth\n"
        "description: Fractalpus automates long multi-step validation pipelines, cross-family reviews, and release gates cleanly\n"
        "---\n"
        + body
    )
    updated, changes = remediate_skill_content(content, path="synth/SKILL.md")
    assert changes
    assert updated.endswith(body)
    assert lint_skill_content(updated, path="synth/SKILL.md")["ok"] is True

    updated_twice, changes_twice = remediate_skill_content(updated, path="synth/SKILL.md")
    assert updated_twice == updated
    assert changes_twice == []


def test_remediate_skill_file_and_dir_on_tmp_path(tmp_path: pathlib.Path) -> None:
    """remediate_skill_file and remediate_skills_dir fix synthetic violating files in tmp_path."""
    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        "name: demo\n"
        "description: >\n"
        "  Fractalpus runs deterministic checks across every repository module, verifies outputs,\n"
        "  and emits structured reports without modifying user code.\n"
        "---\n\n"
        "# Demo\n",
        encoding="utf-8",
    )

    res = remediate_skill_file(skill_md, apply=True)
    assert res["changed"] is True
    assert res["ok"] is True
    assert res["remaining_violations"] == []

    summary = remediate_skills_dir(tmp_path / "skills", apply=True)
    assert summary["ok"] is True
    assert summary["files_checked"] == 1
    assert summary["files_changed"] == 0
    assert summary["remaining_violations"] == 0


def test_skill_lint_probe_wires_remediator() -> None:
    """Verify live skill_lint_probe entrypoint runs the remediator smoke check."""
    from fractalpus.organ_probes.skill_lint_probe import _run_skill_lint_smoke

    ok, detail, evidence = _run_skill_lint_smoke()
    assert ok is True, detail
    assert evidence["remediator_ok"] is True
    assert evidence["files_checked"] == 1
