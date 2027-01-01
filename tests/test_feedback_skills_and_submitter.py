"""Behavioral unit tests for downstream feedback skills, SmartScript, submitter, and CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import feedback_cmd
from fractalpus.feedback.submitter import (
    DEFAULT_TARGET_REPO,
    REQUIRED_CONSENT_PHRASE,
    ConsentError,
    RedactionLeakError,
    SubmissionReceipt,
    submit_feedback,
    validate_consent_phrase,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
SMARTSCRIPT_PATH = REPO_ROOT / "smartscripts" / "packs" / "downstream-feedback.smartscript.json"


def _parse_frontmatter(markdown_text: str) -> dict[str, Any]:
    """Parse leading YAML frontmatter from a SKILL.md file."""
    lines = markdown_text.splitlines()
    assert lines and lines[0].strip() == "---", "Missing opening YAML frontmatter delimiter"
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    assert end_idx is not None, "Missing closing YAML frontmatter delimiter"
    raw = "\n".join(lines[1:end_idx])
    try:
        import yaml  # type: ignore[import-untyped]

        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict), "Frontmatter must deserialize to a mapping"
        return parsed
    except ImportError:
        result: dict[str, Any] = {}
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            val = val.strip().strip('"').strip("'")
            if val.lower() == "true":
                result[key.strip()] = True
            elif val.lower() == "false":
                result[key.strip()] = False
            else:
                result[key.strip()] = val
        return result


# ---------------------------------------------------------------------------
# 1. Skills: fractalpus-feedback and submit-feedback
# ---------------------------------------------------------------------------


def test_fractalpus_feedback_skill_contract() -> None:
    skill_path = SKILLS_DIR / "fractalpus-feedback" / "SKILL.md"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"
    content = skill_path.read_text(encoding="utf-8")

    fm = _parse_frontmatter(content)
    assert fm.get("name") == "fractalpus-feedback"
    assert isinstance(fm.get("description"), str) and fm["description"].strip()
    assert fm.get("disable-slash-command") is True

    assert "ask_question" in content
    assert "downstream-feedback" in content
    assert ".ops/feedback/" in content
    assert "redaction audit receipt" in content.lower()
    assert "[feedback](slashCommand;feedback)" in content


def test_submit_feedback_skill_contract() -> None:
    skill_path = SKILLS_DIR / "submit-feedback" / "SKILL.md"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"
    content = skill_path.read_text(encoding="utf-8")

    fm = _parse_frontmatter(content)
    assert fm.get("name") == "submit-feedback"
    assert isinstance(fm.get("description"), str) and fm["description"].strip()
    assert fm.get("disable-slash-command") is True

    assert "[feedback](slashCommand;feedback)" in content
    assert "verify_redacted" in content
    assert "josh-p-dev/Fractalpus" in content
    assert REQUIRED_CONSENT_PHRASE in content
    assert "ask_question" in content
    assert "never" in content.lower() or "forbid" in content.lower() or "not" in content.lower()


# ---------------------------------------------------------------------------
# 2. SmartScript: downstream-feedback.smartscript.json
# ---------------------------------------------------------------------------


def test_downstream_feedback_smartscript_contract() -> None:
    assert SMARTSCRIPT_PATH.is_file(), f"Missing SmartScript: {SMARTSCRIPT_PATH}"
    data = json.loads(SMARTSCRIPT_PATH.read_text(encoding="utf-8"))

    assert data.get("schema") == "smartscript.v2"
    assert data.get("id") == "downstream-feedback"
    assert data.get("standalone_outside_harness") is True

    stages = data.get("stages")
    assert isinstance(stages, (list, dict)) and len(stages) >= 4
    if isinstance(stages, list):
        stage_ids = {s.get("id") for s in stages if isinstance(s, dict)}
    else:
        stage_ids = set(stages.keys())

    expected_stages = {
        "stage_1_context_and_interview",
        "stage_2_parallel_feedback_gather",
        "stage_3_redact_and_verify",
        "stage_4_save_local_draft",
    }
    assert expected_stages.issubset(stage_ids)


# ---------------------------------------------------------------------------
# 3. Submitter: validate_consent_phrase & submit_feedback
# ---------------------------------------------------------------------------


def test_validate_consent_phrase_exact_match_only() -> None:
    assert validate_consent_phrase(REQUIRED_CONSENT_PHRASE) is True

    invalid_phrases = [
        None,
        "",
        "   ",
        f" {REQUIRED_CONSENT_PHRASE}",
        f"{REQUIRED_CONSENT_PHRASE} ",
        f"{REQUIRED_CONSENT_PHRASE}\n",
        REQUIRED_CONSENT_PHRASE.lower(),
        REQUIRED_CONSENT_PHRASE.upper(),
        REQUIRED_CONSENT_PHRASE[:-1],  # missing period
        f"{REQUIRED_CONSENT_PHRASE} Thanks!",
        "I consent",
        "yes",
    ]
    for phrase in invalid_phrases:
        assert validate_consent_phrase(phrase) is False, f"Should reject: {phrase!r}"


def test_submit_feedback_fail_closed_consent_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("# Clean Feedback\n\nEverything works well.\n", encoding="utf-8")

    calls: list[Any] = []

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise AssertionError("subprocess.run must not be called when consent fails")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    with pytest.raises(ConsentError):
        submit_feedback(draft, consent_phrase=None)

    with pytest.raises(ConsentError):
        submit_feedback(draft, consent_phrase="wrong phrase")

    with pytest.raises(ConsentError):
        submit_feedback(draft, consent_phrase=f" {REQUIRED_CONSENT_PHRASE} ")

    assert calls == []


def test_submit_feedback_fail_closed_redaction_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = tmp_path / "leaky_draft.md"
    secret = "ghp_" + "1234567890abcdefghijklmnopqrstuvwx"
    draft.write_text(f"# Feedback\n\nOops leaked token {secret}\n", encoding="utf-8")

    calls: list[Any] = []

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise AssertionError("subprocess.run must not be called when redaction fails")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    with pytest.raises(RedactionLeakError) as exc_info:
        submit_feedback(draft, consent_phrase=REQUIRED_CONSENT_PHRASE)

    assert secret not in str(exc_info.value), "Error message must never echo raw secrets"
    assert calls == []


def test_submit_feedback_dry_run_no_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = tmp_path / "clean_draft.md"
    draft.write_text("# Helpful UX Suggestion\n\nMore clear error messages would help.\n", encoding="utf-8")

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during dry_run")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    receipt = submit_feedback(
        draft,
        consent_phrase=REQUIRED_CONSENT_PHRASE,
        dry_run=True,
    )
    assert isinstance(receipt, SubmissionReceipt)
    assert receipt.status == "dry_run"
    assert receipt.channel == "none"
    assert receipt.dry_run is True
    assert receipt.url is None
    assert receipt.repo == DEFAULT_TARGET_REPO
    assert receipt.title == "Helpful UX Suggestion"
    as_dict = receipt.to_dict()
    assert as_dict["status"] == "dry_run"
    assert as_dict["dry_run"] is True


@pytest.mark.parametrize(
    ("categories", "expected_cat_id", "expected_cat_name"),
    [
        (
            [
                {"id": "CAT_ANN", "name": "Announcements", "slug": "announcements", "isAnswerable": False},
                {"id": "CAT_GEN", "name": "General", "slug": "general", "isAnswerable": False},
                {"id": "CAT_IDE", "name": "Ideas", "slug": "ideas", "isAnswerable": False},
                {"id": "CAT_FB", "name": "Feedback", "slug": "feedback", "isAnswerable": False},
            ],
            "CAT_FB",
            "Feedback",
        ),
        (
            [
                {"id": "CAT_ANN", "name": "Announcements", "slug": "announcements", "isAnswerable": False},
                {"id": "CAT_GEN", "name": "General", "slug": "general", "isAnswerable": False},
                {"id": "CAT_IDE", "name": "Ideas", "slug": "ideas", "isAnswerable": False},
            ],
            "CAT_IDE",
            "Ideas",
        ),
        (
            [
                {"id": "CAT_ANN", "name": "Announcements", "slug": "announcements", "isAnswerable": False},
                {"id": "CAT_GEN", "name": "General", "slug": "general", "isAnswerable": False},
            ],
            "CAT_GEN",
            "General",
        ),
        (
            [
                {"id": "CAT_ANN", "name": "Announcements", "slug": "announcements", "isAnswerable": False},
                {"id": "CAT_QA", "name": "Q&A", "slug": "q-a", "isAnswerable": True},
            ],
            "CAT_QA",
            "Q&A",
        ),
    ],
)
def test_submit_feedback_discussions_category_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    categories: list[dict[str, Any]],
    expected_cat_id: str,
    expected_cat_name: str,
) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("# Downstream Report\n\nAll good.\n", encoding="utf-8")

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        joined = " ".join(cmd)
        if "createDiscussion" in joined:
            assert expected_cat_id in joined
            payload = {
                "data": {
                    "createDiscussion": {
                        "discussion": {
                            "url": "https://github.com/josh-p-dev/Fractalpus/discussions/99",
                            "number": 99,
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        payload = {
            "data": {
                "repository": {
                    "id": "REPO_ID_123",
                    "hasDiscussionsEnabled": True,
                    "discussionCategories": {"nodes": categories},
                }
            }
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    receipt = submit_feedback(draft, consent_phrase=REQUIRED_CONSENT_PHRASE)
    assert receipt.status == "submitted"
    assert receipt.channel == "discussion"
    assert receipt.category == expected_cat_name
    assert receipt.url == "https://github.com/josh-p-dev/Fractalpus/discussions/99"
    assert len(recorded_cmds) == 2


def test_submit_feedback_issue_fallback_and_label_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("# Issue Fallback Report\n\nDetails here.\n", encoding="utf-8")

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if cmd[:3] == ["gh", "api", "graphql"]:
            payload = {
                "data": {
                    "repository": {
                        "id": "REPO_ID_123",
                        "hasDiscussionsEnabled": False,
                        "discussionCategories": {"nodes": []},
                    }
                }
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[:3] == ["gh", "issue", "create"]:
            if "--label" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="could not add label: 'type:feedback' not found"
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/josh-p-dev/Fractalpus/issues/42\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    receipt = submit_feedback(draft, consent_phrase=REQUIRED_CONSENT_PHRASE)
    assert receipt.status == "submitted"
    assert receipt.channel == "issue"
    assert receipt.url == "https://github.com/josh-p-dev/Fractalpus/issues/42"
    assert len(recorded_cmds) == 3
    assert "--label" in recorded_cmds[1]
    assert "--label" not in recorded_cmds[2]


# ---------------------------------------------------------------------------
# 4. CLI cell: fractalpus.commands.feedback_cmd
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    feedback_cmd.COMMAND_SPEC.register_parser(subparsers)
    return parser


def test_feedback_cmd_spec_and_subcommands() -> None:
    assert feedback_cmd.COMMAND_SPEC.name == "feedback"
    parser = _build_parser()

    for sub in ("interview", "draft", "verify", "list", "submit"):
        args = parser.parse_args(["feedback", sub])
        assert args.command == "feedback"


def test_feedback_cmd_submit_dry_run_and_consent_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("# CLI Dry Run Test\n\nClean content.\n", encoding="utf-8")

    parser = _build_parser()
    args = parser.parse_args(
        [
            "feedback",
            "submit",
            "--file",
            str(draft),
            "--consent-phrase",
            REQUIRED_CONSENT_PHRASE,
            "--dry-run",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "dry_run"
    assert data["dry_run"] is True
    assert data["channel"] == "none"

    bad_args = parser.parse_args(
        [
            "feedback",
            "submit",
            "--file",
            str(draft),
            "--consent-phrase",
            "nope",
            "--dry-run",
        ]
    )
    bad_rc = bad_args.func(bad_args)
    assert bad_rc != 0
