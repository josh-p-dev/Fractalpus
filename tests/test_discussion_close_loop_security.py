"""Behavioral security & wiring tests for GitHub Discussions close-loop."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_cells import feedback_intake_cell
from fractalpus.board_cells import cli as board_cli
from fractalpus.board_cells import lifecycle as board_lifecycle
from fractalpus.feedback import discussion_sync

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_discussion_node(
    *,
    disc_id: str = "D_kwDOtest1",
    number: int = 42,
    author_login: str = "josh-p-dev",
    author_association: str = "OWNER",
    title: str = "Test feedback discussion",
    body: str = "Please improve the widget flow.",
) -> dict[str, Any]:
    return {
        "id": disc_id,
        "number": number,
        "url": f"https://github.com/josh-p-dev/Fractalpus/discussions/{number}",
        "title": title,
        "body": body,
        "createdAt": "2026-12-30T00:00:00Z",
        "updatedAt": "2026-12-30T01:00:00Z",
        "authorAssociation": author_association,
        "author": {"login": author_login},
        "category": {"name": "Ideas"},
    }


def _make_graphql_runner(
    *,
    discussions: list[dict[str, Any]] | None = None,
    calls: list[list[str]] | None = None,
) -> Any:
    recorded = calls if calls is not None else []
    nodes = discussions if discussions is not None else []

    def _runner(cmd: list[str], *args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        cmd_list = [str(part) for part in cmd]
        recorded.append(cmd_list)
        joined = " ".join(cmd_list)
        if "addDiscussionComment" in joined:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "data": {
                            "addDiscussionComment": {
                                "comment": {
                                    "id": "DC_kwDOtest1",
                                    "url": "https://github.com/josh-p-dev/Fractalpus/discussions/42#discussioncomment-1",
                                }
                            }
                        }
                    }
                ),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "data": {
                        "repository": {
                            "discussions": {
                                "nodes": nodes,
                            }
                        }
                    }
                }
            ),
            stderr="",
        )

    return _runner


def _mutation_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if "addDiscussionComment" in " ".join(c)]


def _synthetic_secrets() -> dict[str, str]:
    """Construct synthetic secret fixtures via concatenation for hygiene."""
    return {
        "openai": "sk" + "-proj-" + "synthetic1234567890abcdef",
        "ghp": "ghp" + "_" + "syntheticTokenValue1234567890",
        "gh_pat": "github" + "_pat_" + "syntheticFineGrainedToken123456",
        "google": "AIza" + "SyntheticKeyValue1234567890abcdef",
        "aws": "AKIA" + "SYNTHETICEXAMPLE12",
        "pem": "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----",
        "bearer": "Bearer " + "synthetic.jwt.payload1234567890",
    }


def _synthetic_paths() -> dict[str, str]:
    """Construct synthetic host paths via concatenation for hygiene."""
    win_drive = "C" + ":" + "\\Users\\" + "alice\\secret.txt"
    mac_path = "/" + "Users" + "/alice/project/secret.env"
    linux_path = "/" + "home" + "/alice/project/config.json"
    return {"windows": win_drive, "macos": mac_path, "linux": linux_path}


class TestSoleFounderOwnerGate:
    """Sole-founder OWNER gate must fail closed before any mutation."""

    def test_owner_josh_p_dev_allowed(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []
        runner = _make_graphql_runner(
            discussions=[
                _make_discussion_node(
                    author_login="josh-p-dev",
                    author_association="OWNER",
                )
            ],
            calls=calls,
        )
        res = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body="Received and tracking.",
            kind="intake",
            dedup_key="intake-42",
            author_login="josh-p-dev",
            author_association="OWNER",
            runner=runner,
        )
        assert res["ok"] is True
        assert res.get("deduped") is not True
        assert len(_mutation_calls(calls)) == 1

    @pytest.mark.parametrize(
        ("login", "association"),
        [
            ("josh-p-dev", "COLLABORATOR"),
            ("josh-p-dev", "MEMBER"),
            ("josh-p-dev", "CONTRIBUTOR"),
            ("josh-p-dev", "NONE"),
            ("josh-p-dev", ""),
            ("spoofed-user", "OWNER"),
            ("josh-p-dev-fake", "OWNER"),
            ("", "OWNER"),
            ("", ""),
        ],
    )
    def test_non_owner_or_spoofed_rejected_without_mutation(
        self,
        tmp_path: Path,
        login: str,
        association: str,
    ) -> None:
        calls: list[list[str]] = []
        runner = _make_graphql_runner(calls=calls)
        res = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body="Should never post.",
            kind="intake",
            dedup_key=f"reject-{login}-{association}",
            author_login=login,
            author_association=association,
            runner=runner,
        )
        assert res["ok"] is False
        assert res["skipped"] is True
        assert res["reason"] == "non_owner_rejected"
        assert _mutation_calls(calls) == []


class TestBucketARedactionAndLeakGate:
    """Bucket-A redaction and fail-closed leak gate before mutation."""

    def test_redacts_paths_and_synthetic_secrets_before_mutation(
        self, tmp_path: Path
    ) -> None:
        secrets = _synthetic_secrets()
        paths = _synthetic_paths()
        raw_body = "\n".join(
            [
                f"win={paths['windows']}",
                f"mac={paths['macos']}",
                f"lin={paths['linux']}",
                *[f"{k}={v}" for k, v in secrets.items()],
            ]
        )
        calls: list[list[str]] = []
        runner = _make_graphql_runner(calls=calls)
        res = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body=raw_body,
            kind="closeout",
            dedup_key="redact-42",
            author_login="josh-p-dev",
            author_association="OWNER",
            runner=runner,
        )
        assert res["ok"] is True
        mutations = _mutation_calls(calls)
        assert len(mutations) == 1
        sent = " ".join(mutations[0])
        for val in secrets.values():
            assert val not in sent
        for val in paths.values():
            assert val not in sent

    def test_surviving_leak_raises_value_error_with_zero_mutations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            discussion_sync,
            "redact_text",
            lambda text, **_kw: SimpleNamespace(redacted_text=text),
        )
        calls: list[list[str]] = []
        runner = _make_graphql_runner(calls=calls)
        leaked = "leaked token " + "ghp" + "_" + "syntheticTokenValue1234567890"
        with pytest.raises(ValueError):
            discussion_sync.post_discussion_comment(
                repo_root=tmp_path,
                discussion_id="D_kwDOtest1",
                discussion_number=42,
                body=leaked,
                kind="intake",
                dedup_key="leak-42",
                author_login="josh-p-dev",
                author_association="OWNER",
                runner=runner,
            )
        assert _mutation_calls(calls) == []


class TestIdempotentSyncStateDedup:
    """Repeated calls/ticks produce exactly one mutation; dry_run writes nothing."""

    def test_repeated_calls_dedup_via_state_file(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []
        runner = _make_graphql_runner(calls=calls)
        first = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body="First comment.",
            kind="intake",
            dedup_key="same-key",
            author_login="josh-p-dev",
            author_association="OWNER",
            runner=runner,
        )
        second = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body="Second duplicate comment.",
            kind="intake",
            dedup_key="same-key",
            author_login="josh-p-dev",
            author_association="OWNER",
            runner=runner,
        )
        assert first["ok"] is True
        assert second["ok"] is True
        assert second["skipped"] is True
        assert second["reason"] == "duplicate"
        assert len(_mutation_calls(calls)) == 1
        state_path = tmp_path / ".ops" / "discussion_sync_state.json"
        assert state_path.is_file()

    def test_dry_run_makes_zero_mutations_and_writes_zero_state(
        self, tmp_path: Path
    ) -> None:
        calls: list[list[str]] = []
        runner = _make_graphql_runner(calls=calls)
        res = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_id="D_kwDOtest1",
            discussion_number=42,
            body="Dry run comment.",
            kind="intake",
            dedup_key="dry-42",
            author_login="josh-p-dev",
            author_association="OWNER",
            dry_run=True,
            runner=runner,
        )
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert _mutation_calls(calls) == []
        state_path = tmp_path / ".ops" / "discussion_sync_state.json"
        assert not state_path.exists()


class TestLifecycleCloseLoop:
    """Lifecycle parsing, CLI subcommands, and heartbeat cell wiring."""

    def test_extract_origin_discussion_numbers_parses_and_dedups(self) -> None:
        text = (
            "Origin-Discussion: #42\n"
            "Discussion: #42\n"
            "Origin-Discussion: #99\n"
            "Discussion: #0\n"
            "Origin-Discussion: #-5\n"
            "Discussion: #notanumber"
        )
        numbers = discussion_sync.extract_origin_discussion_numbers(text)
        assert numbers == [42, 99]

    def test_board_cli_parses_sync_and_comment_subcommands(self) -> None:
        parser = board_cli._build_parser()
        sync_args = parser.parse_args(["sync-discussions", "--dry-run"])
        assert sync_args.func is board_cli.cmd_sync_discussions
        comment_args = parser.parse_args(
            [
                "comment-discussion",
                "--discussion",
                "42",
                "--body",
                "Update",
                "--dry-run",
            ]
        )
        assert comment_args.func is board_cli.cmd_comment_discussion

    def test_lifecycle_exposes_create_and_close_handlers(self) -> None:
        assert callable(board_lifecycle.cmd_create)
        assert callable(board_lifecycle.cmd_close)

    def test_feedback_intake_tick_invokes_discussion_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync_calls: list[dict[str, Any]] = []

        def _fake_sync(**kwargs: Any) -> dict[str, Any]:
            sync_calls.append(kwargs)
            return {"ok": True, "synced_count": 1}

        monkeypatch.setattr(
            feedback_intake_cell.discussion_sync, "sync_discussions", _fake_sync
        )
        res = feedback_intake_cell.run_feedback_intake_tick(
            repo_root=tmp_path,
            dry_run=True,
            fetcher=lambda *_a, **_kw: [],
        )
        assert res["ok"] is True
        assert len(sync_calls) == 1


class TestLiveEntrypointWiring:
    """Live organ wiring gate must pass with zero findings."""

    def test_check_organ_wiring_exits_zero(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "scripts" / "check_organ_wiring.py"),
                "--diff-base",
                "origin/main",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
