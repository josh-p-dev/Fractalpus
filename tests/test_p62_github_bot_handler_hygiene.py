"""Behavioral tests for P62.3 GitHub bot handler hygiene, deduplication, and payload guards."""
from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from fractalpus.github_bot.__main__ import main as cli_main
from fractalpus.github_bot.handler import (
    EventDeduplicator,
    handle_event,
    reset_event_deduplicator,
)
from fractalpus.github_bot.hygiene import sanitize_value, scan_and_redact


def _synthetic_secrets() -> dict[str, tuple[str, str]]:
    """Construct synthetic secret-like strings dynamically (never literal tokens)."""
    return {
        "github_pat": ("ghp_" + "a" * 36, "github_pat"),
        "openrouter_api_key": ("sk-or-v1-" + "b" * 32, "openrouter_api_key"),
        "anthropic_api_key": ("sk-ant-" + "c" * 32, "anthropic_api_key"),
        "bearer_token": ("Bearer " + "d" * 24, "bearer_token"),
        "jwt_token": (
            "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12,
            "jwt_token",
        ),
        "generic_api_key": ("api_" + "key=" + "e" * 24, "generic_api_key"),
    }


def _synthetic_paths() -> dict[str, str]:
    """Construct synthetic machine-local paths dynamically."""
    return {
        "windows_user_path": "C:" + "\\" + "Users" + "\\" + "alice" + "\\secret.txt",
        "windows_drive_path": "D:" + "\\" + "Work" + "\\repo",
        "linux_home_path": "/home/" + "alice" + "/app",
        "macos_user_path": "/Users/" + "alice" + "/app",
        "unc_path": "\\\\" + "fileserver" + "\\share\\doc.txt",
    }


# ---------------------------------------------------------------------------
# 1. Strict Public-Hygiene Redaction (hygiene.py + wired into handler.py)
# ---------------------------------------------------------------------------


def test_scan_and_redact_blocks_all_synthetic_secrets() -> None:
    for label, (secret_val, expected_rule) in _synthetic_secrets().items():
        text = f"Leaked credential ({label}): {secret_val} in output"
        result = scan_and_redact(text)
        assert result.passed is False, f"Expected blocking finding for {label}"
        assert secret_val not in result.sanitized_text
        assert f"[REDACTED:{expected_rule}]" in result.sanitized_text
        assert any(f.rule == expected_rule and f.blocking for f in result.findings)


def test_scan_and_redact_blocks_machine_local_paths_but_preserves_placeholders() -> None:
    for label, local_path in _synthetic_paths().items():
        result = scan_and_redact(f"File at {local_path}")
        assert result.passed is False, f"Expected blocking finding for {label}"
        assert local_path not in result.sanitized_text
        assert "[REDACTED:" in result.sanitized_text
        assert any(f.blocking and f.kind == "path" for f in result.findings)

    placeholder = "C:" + "\\" + "Users" + "\\" + "<user>" + "\\repo"
    clean = scan_and_redact(f"Example path: {placeholder}")
    assert clean.passed is True
    assert placeholder in clean.sanitized_text
    assert clean.findings == ()


def test_sanitize_value_recursively_redacts_without_mutating_inputs() -> None:
    secret = "sk-or-v1-" + "f" * 32
    local_path = "D:" + "\\" + "Work" + "\\repo\\notes.md"
    nested: dict[str, Any] = {
        "top": f"token={secret}",
        "items": [local_path, ("nested", secret)],
        "count": 7,
    }
    original_snapshot = {
        "top": nested["top"],
        "items": [nested["items"][0], nested["items"][1]],
        "count": nested["count"],
    }

    sanitized, findings = sanitize_value(nested)

    # Input must not be mutated.
    assert nested == original_snapshot
    assert isinstance(sanitized, dict)
    assert isinstance(sanitized["items"], list)
    assert isinstance(sanitized["items"][1], tuple)

    assert secret not in sanitized["top"]
    assert local_path not in sanitized["items"][0]
    assert secret not in sanitized["items"][1][1]
    assert sanitized["count"] == 7
    assert any(f.blocking for f in findings)


def test_handle_event_redacts_working_directory_and_secrets_everywhere() -> None:
    local_wd = "D:" + "\\" + "Work" + "\\private_repo"
    secret = "ghp_" + "g" * 36
    result = handle_event(
        comment_body=f"@fractalpus review please check {secret}",
        author="maintainer",
        author_association="MEMBER",
        pr_number=42,
        repo="org/repo",
        working_directory=local_wd,
        dry_run=True,
    )

    assert local_wd not in result.response_markdown
    assert local_wd not in result.response_json
    assert secret not in result.response_markdown
    assert secret not in result.response_json
    assert local_wd not in json.dumps(result.details)
    assert result.hygiene_passed is False


def test_handle_event_redacts_post_comment_http_error_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaked_token = "Bearer " + "h" * 24
    local_path = "/home/" + "alice" + "/secret.json"

    def _raise_http_error(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.HTTPError(
            url="https://api.github.com/repos/org/repo/issues/1/comments",
            code=500,
            msg="Internal Server Error",
            hdrs={},  # type: ignore[arg-type]
            fp=None,
        )

    monkeypatch.setenv("TEST_GH_TOKEN", "ghp_" + "i" * 36)
    monkeypatch.setattr(
        "fractalpus.github_bot.handler.post_pr_comment",
        lambda **_kw: (_ for _ in ()).throw(
            RuntimeError(f"API failed with {leaked_token} at {local_path}")
        ),
    )

    result = handle_event(
        comment_body="@fractalpus review",
        author="maintainer",
        author_association="MEMBER",
        pr_number=1,
        repo="org/repo",
        dry_run=False,
        post_comment=True,
        github_token_env="TEST_GH_TOKEN",
    )

    assert result.status == "error"
    assert leaked_token not in result.response_markdown
    assert leaked_token not in result.response_json
    assert local_path not in result.response_markdown
    assert local_path not in result.response_json


# ---------------------------------------------------------------------------
# 2. Strict Idempotent Event-ID Deduplication (handler.py)
# ---------------------------------------------------------------------------


def test_event_deduplicator_lifecycle() -> None:
    dedup = EventDeduplicator()
    assert dedup.size() == 0
    assert dedup.contains("evt-1") is False

    # First sight returns False and records it.
    assert dedup.check_and_mark("evt-1") is False
    assert dedup.contains("evt-1") is True
    assert dedup.size() == 1

    # Duplicate sight returns True.
    assert dedup.check_and_mark("evt-1") is True
    assert dedup.size() == 1

    dedup.clear()
    assert dedup.size() == 0
    assert dedup.contains("evt-1") is False


def test_handle_event_deduplicates_explicit_event_id() -> None:
    dedup = EventDeduplicator()
    first = handle_event(
        comment_body="@fractalpus triage",
        author="maintainer",
        author_association="OWNER",
        pr_number=10,
        repo="org/repo",
        dry_run=True,
        event_id="deliv-123",
        deduplicator=dedup,
    )
    assert first.status == "ok"
    assert first.triggered is True

    second = handle_event(
        comment_body="@fractalpus triage",
        author="maintainer",
        author_association="OWNER",
        pr_number=10,
        repo="org/repo",
        dry_run=True,
        event_id="deliv-123",
        deduplicator=dedup,
    )
    assert second.status == "ignored"
    assert second.triggered is False
    assert second.details["reason"] == "duplicate_event"
    assert second.details["duplicate"] is True
    assert second.details["event_id"] == "deliv-123"


def test_handle_event_deduplicates_from_payload_and_event_file(tmp_path: Path) -> None:
    dedup_payload = EventDeduplicator()
    payload = {
        "delivery_id": "deliv-payload-99",
        "comment": {
            "body": "@fractalpus review",
            "user": {"login": "alice"},
            "author_association": "MEMBER",
        },
        "issue": {"number": 5},
        "repository": {"full_name": "org/repo"},
    }
    first = handle_event(event_payload=payload, dry_run=True, deduplicator=dedup_payload)
    second = handle_event(event_payload=payload, dry_run=True, deduplicator=dedup_payload)
    assert first.status == "ok"
    assert first.triggered is True
    assert second.status == "ignored"
    assert second.triggered is False
    assert second.details["reason"] == "duplicate_event"
    assert second.details["duplicate"] is True

    dedup_file = EventDeduplicator()
    event_file = tmp_path / "event.json"
    file_payload = {
        "event_id": "deliv-file-77",
        "comment": {
            "body": "@fractalpus triage",
            "user": {"login": "bob"},
            "author_association": "COLLABORATOR",
        },
        "issue": {"number": 8},
        "repository": {"full_name": "org/repo"},
    }
    event_file.write_text(json.dumps(file_payload), encoding="utf-8")

    r1 = handle_event(event_path=event_file, dry_run=True, deduplicator=dedup_file)
    r2 = handle_event(event_path=event_file, dry_run=True, deduplicator=dedup_file)
    assert r1.status == "ok"
    assert r1.triggered is True
    assert r2.status == "ignored"
    assert r2.triggered is False
    assert r2.details["reason"] == "duplicate_event"


# ---------------------------------------------------------------------------
# 3. Graceful Malformed-Payload Rejection (handler.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_payload",
    [
        ["not", "a", "dict"],
        12345,
        "raw-string-payload",
        {},
        {"comment": "not-a-dict"},
        {"comment": {"body": 999}},
        {"issue": "not-a-dict"},
    ],
)
def test_handle_event_rejects_malformed_event_payloads(bad_payload: Any) -> None:
    result = handle_event(event_payload=bad_payload, dry_run=True)
    assert result.status == "error"
    assert result.triggered is False
    assert result.details["reason"] == "malformed_payload"


def test_handle_event_rejects_missing_and_corrupted_event_path_without_leaking_path(
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "does_not_exist_event.json"
    res_missing = handle_event(event_path=missing_path, dry_run=True)
    assert res_missing.status == "error"
    assert res_missing.triggered is False
    assert res_missing.details["reason"] == "malformed_payload"
    assert str(missing_path) not in res_missing.response_markdown
    assert str(missing_path) not in res_missing.response_json

    corrupt_path = tmp_path / "corrupt_event.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    res_corrupt = handle_event(event_path=corrupt_path, dry_run=True)
    assert res_corrupt.status == "error"
    assert res_corrupt.triggered is False
    assert res_corrupt.details["reason"] == "malformed_payload"
    assert str(corrupt_path) not in res_corrupt.response_markdown
    assert str(corrupt_path) not in res_corrupt.response_json


def test_handle_event_rejects_non_string_comment_body() -> None:
    result = handle_event(
        comment_body=12345,  # type: ignore[arg-type]
        author="maintainer",
        author_association="MEMBER",
        dry_run=True,
    )
    assert result.status == "error"
    assert result.triggered is False
    assert result.details["reason"] == "malformed_payload"


# ---------------------------------------------------------------------------
# 4. Live Entrypoint Dispatch (`python -m fractalpus.github_bot`)
# ---------------------------------------------------------------------------


def test_cli_main_live_dispatch_with_event_file_and_github_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset_event_deduplicator()
    event_file = tmp_path / "cli_event.json"
    output_file = tmp_path / "github_output.txt"
    payload = {
        "delivery_id": "cli-deliv-001",
        "comment": {
            "body": "@fractalpus review",
            "user": {"login": "maintainer"},
            "author_association": "MEMBER",
        },
        "issue": {"number": 101},
        "repository": {"full_name": "org/repo"},
    }
    event_file.write_text(json.dumps(payload), encoding="utf-8")

    exit_code = cli_main([
        "--event-path",
        str(event_file),
        "--dry-run",
        "--github-output",
        str(output_file),
    ])

    captured = capsys.readouterr()
    assert exit_code == 0
    parsed = json.loads(captured.out)
    assert parsed["status"] == "ok"
    assert parsed["triggered"] is True
    assert parsed["command"] == "review"

    output_text = output_file.read_text(encoding="utf-8")
    assert "status=ok" in output_text
    assert "triggered=true" in output_text
    assert "command=review" in output_text
