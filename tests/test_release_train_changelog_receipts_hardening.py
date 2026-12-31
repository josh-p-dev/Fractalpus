"""Behavioral tests for release-train changelog and receipt hardening."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.release_train.changelog import (
    build_structured_changelog,
    render_markdown_changelog,
    validate_public_text,
)
from fractalpus.release_train.git_history import ParsedCommit
from fractalpus.release_train.receipts import (
    load_latest_behavioral_delta_receipt,
    load_latest_receipt,
    record_clean_micro_release,
    validate_receipt_payload,
    write_behavioral_delta_receipt,
    write_latest_notification,
    write_receipt,
)


def _make_commit(
    *,
    sha: str = "abcdef1234567890",
    commit_type: str = "feat",
    scope: str = "train",
    description: str = "add deterministic receipt validation",
    breaking: bool = False,
    pr_number: int | None = 42,
) -> ParsedCommit:
    return ParsedCommit(
        sha=sha,
        short_sha=sha[:7],
        subject=f"{commit_type}({scope}): {description}",
        commit_type=commit_type,
        scope=scope,
        description=description,
        breaking=breaking,
        pr_number=pr_number,
        body="",
    )


def _synthetic_secrets() -> list[str]:
    return [
        "sk" + "-" + "A" * 24,
        "ghp" + "_" + "B" * 24,
        "github_pat" + "_" + "C" * 24,
        "AKIA" + "0123456789ABCDEF",
        "Bear" + "er " + "tok_" + "x" * 20,
        "-----BEGIN " + "RSA PRIVATE KEY-----",
    ]


def _synthetic_host_paths() -> list[str]:
    return [
        "C:" + "\\Users\\" + "alice" + "\\project",
        "/" + "Users/" + "alice" + "/repo",
        "/" + "home/" + "alice" + "/workspace",
    ]


def test_changelog_valid_roundtrip() -> None:
    commits = [
        _make_commit(commit_type="feat", description="add validation"),
        _make_commit(
            sha="1234567890abcdef",
            commit_type="fix",
            description="reject bad float",
            breaking=True,
            pr_number=99,
        ),
    ]
    structured = build_structured_changelog(
        commits,
        version="v1.2.3",
        previous_tag="v1.2.2",
        github_repo="example-org/example-repo",
    )
    assert structured["total_commits"] == 2
    assert len(structured["breaking_changes"]) == 1
    md = render_markdown_changelog(structured)
    assert "## v1.2.3" in md
    assert "### Breaking Changes" in md
    assert "### Features" in md
    assert "### Bug Fixes" in md


@pytest.mark.parametrize("secret", _synthetic_secrets())
def test_changelog_rejects_secrets(secret: str) -> None:
    with pytest.raises(ValueError, match="Bucket-A violation"):
        validate_public_text(f"leaked {secret} here")
    with pytest.raises(ValueError, match="Bucket-A violation"):
        build_structured_changelog([_make_commit(description=f"use {secret}")])


@pytest.mark.parametrize("host_path", _synthetic_host_paths())
def test_changelog_rejects_host_paths(host_path: str) -> None:
    with pytest.raises(ValueError, match="Bucket-A violation"):
        validate_public_text(f"path {host_path}")
    with pytest.raises(ValueError, match="Bucket-A violation"):
        render_markdown_changelog(
            {
                "version": "v1.0.0",
                "sections": [{"key": "feat", "title": "Features", "entries": []}],
            },
            verified_live_delta_markdown=f"built at {host_path}",
        )


def test_changelog_rejects_malformed_schema_and_non_finite() -> None:
    with pytest.raises(TypeError, match="non-string sequence"):
        build_structured_changelog("not-a-sequence")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be a dict"):
        render_markdown_changelog(["bad"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Non-finite float"):
        render_markdown_changelog({"version": "v1.0.0", "score": math.nan})
    with pytest.raises(ValueError, match="Non-finite float"):
        render_markdown_changelog({"version": "v1.0.0", "score": math.inf})
    with pytest.raises(ValueError, match="list of dicts"):
        render_markdown_changelog({"version": "v1.0.0", "sections": ["bad"]})


def test_receipt_write_and_load_valid(tmp_path: Path) -> None:
    payload = {"tag": "v1.2.3", "ok": True, "count": 3}
    written = write_receipt(tmp_path, payload)
    assert written.is_file()
    assert load_latest_receipt(tmp_path) == payload

    delta_written = write_behavioral_delta_receipt(tmp_path, {"delta": "clean"})
    assert delta_written.is_file()
    assert load_latest_behavioral_delta_receipt(tmp_path) == {"delta": "clean"}

    notif = write_latest_notification(tmp_path, {"status": "ok"})
    assert notif.is_file()
    assert json.loads(notif.read_text(encoding="utf-8")) == {"status": "ok"}


def test_receipt_rejects_non_finite_and_bad_schema(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="must be a dict"):
        validate_receipt_payload(["not", "a", "dict"])
    with pytest.raises(ValueError, match="missing required field"):
        validate_receipt_payload({"a": 1}, required_fields=("a", "b"))
    with pytest.raises(ValueError, match="Non-finite float"):
        write_receipt(tmp_path, {"metric": math.nan})
    with pytest.raises(ValueError, match="Non-finite float"):
        write_receipt(tmp_path, {"metric": math.inf})

    # Corrupted NaN JSON on disk fails closed to None on load.
    latest_dir = tmp_path / ".ops" / "release_train"
    latest_dir.mkdir(parents=True, exist_ok=True)
    (latest_dir / "latest.json").write_text('{"metric": NaN}\n', encoding="utf-8")
    (latest_dir / "behavioral_delta_latest.json").write_text(
        '{"metric": Infinity}\n', encoding="utf-8"
    )
    assert load_latest_receipt(tmp_path) is None
    assert load_latest_behavioral_delta_receipt(tmp_path) is None


@pytest.mark.parametrize("secret", _synthetic_secrets())
def test_receipt_rejects_secrets(secret: str) -> None:
    with pytest.raises(ValueError, match="Bucket-A violation"):
        validate_receipt_payload({"token": secret}, allow_local_paths=True)


@pytest.mark.parametrize("host_path", _synthetic_host_paths())
def test_receipt_rejects_host_paths_when_public(host_path: str) -> None:
    with pytest.raises(ValueError, match="Bucket-A violation"):
        validate_receipt_payload({"cwd": host_path}, allow_local_paths=False)


def test_record_clean_micro_release_validates_tag(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        record_clean_micro_release(tmp_path, tag="   ")
    state = record_clean_micro_release(tmp_path, tag="v1.2.3")
    assert state["clean_micro_releases"] == 1
    assert state["last_tag"] == "v1.2.3"
