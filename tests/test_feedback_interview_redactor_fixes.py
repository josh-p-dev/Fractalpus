"""Behavioral tests for feedback collector, redactor, and emergent_interview fixes (#6033)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fractalpus.feedback import collector
from fractalpus.feedback.collector import collect_ops_signals, collect_runtime_metadata
from fractalpus.feedback.redactor import (
    VALID_REDACTION_TIERS,
    redact_text,
    verify_redacted,
)
from fractalpus.skill_prefs.emergent_interview import (
    _WORKSPACE_SUBDIRS,
    _inspect_git,
    _read_git_head_direct,
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)


def test_runtime_metadata_reads_pyproject_version_and_gear_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fractalpus._paths.get_plugin_root", lambda: None)
    monkeypatch.setattr(collector.fractalpus, "__file__", None)

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.8.7"\n',
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"gear_state": {"active_gear": "turbo"}, "autonomy_profile": "full"}),
        encoding="utf-8",
    )
    (tmp_path / "skills" / "alpha").mkdir(parents=True)
    (tmp_path / ".ops" / "skills" / "beta").mkdir(parents=True)
    (tmp_path / "smartscripts").mkdir(parents=True)
    (tmp_path / "smartscripts" / "check.py").write_text("# ok\n", encoding="utf-8")
    (tmp_path / "smartscripts" / "packs").mkdir(parents=True)
    (tmp_path / "smartscripts" / "packs" / "core.json").write_text("{}", encoding="utf-8")

    meta = collect_runtime_metadata(tmp_path)
    assert meta["fractalpus_version"] == "9.8.7"
    assert meta["active_gear"] == "turbo"
    assert meta["autonomy_profile"] == "full"
    assert meta["skills_count"] == 2
    assert meta["smartscripts_count"] == 2


def test_ops_signals_counts_shift_handoffs_and_smartscripts(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    (ops / "handoffs").mkdir(parents=True)
    (ops / "shift_handoffs").mkdir(parents=True)
    (ops / "handoffs" / "h1.md").write_text("# h1\n", encoding="utf-8")
    (ops / "shift_handoffs" / "h2.json").write_text("{}", encoding="utf-8")
    (ops / "SHIFT_HANDOFF.md").write_text("# root handoff\n", encoding="utf-8")

    signals = collect_ops_signals(tmp_path)
    assert signals["shift_handoffs_count"] == 3


def test_gpu_info_uses_cache_and_higher_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "_GPU_INFO_CACHE", (False, None))
    monkeypatch.setattr(collector.sys, "platform", "win32")

    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> MagicMock:
        captured["timeout"] = kwargs.get("timeout")
        captured["calls"] = int(captured.get("calls", 0)) + 1  # type: ignore[arg-type]
        m = MagicMock()
        m.returncode = 0
        m.stdout = "Test GPU 9000\n"
        return m

    monkeypatch.setattr(collector.subprocess, "run", fake_run)

    first = collector._get_gpu_info()
    second = collector._get_gpu_info()
    assert first == "Test GPU 9000"
    assert second == "Test GPU 9000"
    assert captured["timeout"] == 15
    assert captured["calls"] == 1


def test_redactor_preserves_short_labels_and_redacts_real_repo_slugs() -> None:
    text = "Priority P0/P1 for L1/L2 I/O and A/B tests, not acme/secret-app or org1/private_repo."
    res = redact_text(text, tier="strict")
    assert "P0/P1" in res.redacted_text
    assert "L1/L2" in res.redacted_text
    assert "I/O" in res.redacted_text
    assert "A/B" in res.redacted_text
    assert "acme/secret-app" not in res.redacted_text
    assert "org1/private_repo" not in res.redacted_text
    assert res.redacted_text.count("[REDACTED_REPO]") == 2
    assert verify_redacted(res.redacted_text, tier="strict").passed


def test_read_git_head_direct_and_timeout_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    (git_dir / "logs").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/feat/demo\n", encoding="utf-8")
    (git_dir / "logs" / "HEAD").write_text("abc\ndef\nghi\n", encoding="utf-8")

    is_git, branch, reflog_count = _read_git_head_direct(tmp_path)
    assert is_git is True
    assert branch == "feat/demo"
    assert reflog_count == 3

    def raise_timeout(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr("fractalpus.skill_prefs.emergent_interview.subprocess.run", raise_timeout)
    commits, active_branch, _has_remote, _hot = _inspect_git(tmp_path)
    assert active_branch == "feat/demo"
    assert commits == 3


def test_workspace_subdirs_expanded_and_render_accepts_plan(tmp_path: Path) -> None:
    for expected in ("libs", "native", "tools", "scripts", "plugins"):
        assert expected in _WORKSPACE_SUBDIRS

    ctx = inspect_project_context(tmp_path)
    plan = generate_emergent_interview("feedback", ctx, use_learned_prefs=False)
    payload_from_plan = render_ask_question_payload(plan)
    payload_from_round = render_ask_question_payload(plan.rounds[0])
    assert payload_from_plan == payload_from_round
    assert len(payload_from_plan) >= 3


def test_feedback_interview_vocabularies_match_redactor_and_collector(tmp_path: Path) -> None:
    ctx = inspect_project_context(tmp_path)
    plan = generate_emergent_interview("feedback", ctx, use_learned_prefs=False)
    by_key = {q.key: q for q in plan.rounds[0].questions}

    redaction_keys = {
        opt.replace("(Recommended) ", "").split("—", 1)[0].strip()
        for opt in by_key["redaction_tier"].options
    }
    assert redaction_keys == set(VALID_REDACTION_TIERS)

    spec_keys = {
        opt.replace("(Recommended) ", "").split("—", 1)[0].strip()
        for opt in by_key["system_specs_level"].options
    }
    assert spec_keys == {"none", "os_only", "full_specs"}

    spec = build_parameterized_execution_spec("feedback", ctx, {})
    assert spec["redaction_tier"] in VALID_REDACTION_TIERS
    assert spec["system_specs_level"] in {"none", "os_only", "full_specs"}
