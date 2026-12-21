"""Offline unit and CLI tests for Wave 23-E Mode 1 Multi-Human Co-Swarming (#646, Epic #619)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus.team_coswarm as tc
from fractalpus.team_coswarm import (
    EXIT_COLLISION_OR_SECURITY,
    EXIT_ERROR,
    EXIT_OK,
    GitHubLeaseStore,
    InMemoryLeaseStore,
    LeaseConflictError,
    LeaseRecord,
    TeamCoswarmError,
    TeamSecurityError,
    acquire_lease,
    compute_team_branch,
    globs_overlap,
    join_team,
    lease_status,
    parse_ttl_seconds,
    release_lease,
    renew_lease,
    validate_github_handle,
    verify_local_config_gitignored,
)
import scripts.fractalpus_cli as fcli
import scripts.gh_board as ghb


T0 = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc)


def _init_git_repo(path: Path, *, gitignore: str | None = "*.local.json\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
    if gitignore is not None:
        (path / ".gitignore").write_text(gitignore, encoding="utf-8")
    return path


def _make_record(
    *,
    issue: int = 10,
    holder: str = "Alice",
    globs: tuple[str, ...] = ("src/api/",),
    fencing_token: int = 1,
    ttl_seconds: int = 3600,
    now: datetime = T0,
    comment_id: int | str | None = None,
) -> LeaseRecord:
    return LeaseRecord(
        issue=issue,
        holder=holder,
        globs=globs,
        fencing_token=fencing_token,
        acquired_utc=now.isoformat().replace("+00:00", "Z"),
        expires_utc=(now + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z"),
        ttl_seconds=ttl_seconds,
        comment_id=comment_id,
    )


# ---------------------------------------------------------------------------
# 1. validate_github_handle
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "handle",
    [
        "a",
        "Z",
        "9",
        "ab",
        "Alice",
        "octo-cat",
        "Josh-P-Dev",
        "a" + "b" * 37 + "c",  # exact max length 39
    ],
)
def test_validate_github_handle_valid_preserves_case(handle: str) -> None:
    assert validate_github_handle(handle) == handle


@pytest.mark.parametrize(
    "bad_handle",
    [
        "@user",
        "-lead",
        "trail-",
        "a/b",
        "a..b",
        "a\\b",
        "a" * 40,
        "alice bob",
        " alice",
        "alice ",
        "alice\n",
        "",
        "   ",
        None,
        123,
        ["alice"],
    ],
)
def test_validate_github_handle_rejects_invalid(bad_handle: Any) -> None:
    with pytest.raises(TeamSecurityError):
        validate_github_handle(bad_handle)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. verify_local_config_gitignored
# ---------------------------------------------------------------------------

def test_verify_local_config_gitignored_passes_when_ignored(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", gitignore=".ops/fractalpus.local.json\n")
    verify_local_config_gitignored(repo)


def test_verify_local_config_gitignored_fails_when_missing_from_gitignore(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", gitignore="# empty\n")
    with pytest.raises(TeamSecurityError):
        verify_local_config_gitignored(repo)


def test_verify_local_config_gitignored_fails_when_tracked(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", gitignore=".ops/fractalpus.local.json\n")
    cfg_path = repo / ".ops" / "fractalpus.local.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('{"team": {"handle": "alice"}}\n', encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "-f", ".ops/fractalpus.local.json"],
        check=True,
    )
    with pytest.raises(TeamSecurityError):
        verify_local_config_gitignored(repo)


def test_verify_local_config_gitignored_fails_when_not_git_repo(tmp_path: Path) -> None:
    non_repo = tmp_path / "not_a_repo"
    non_repo.mkdir()
    with pytest.raises(TeamSecurityError):
        verify_local_config_gitignored(non_repo)


# ---------------------------------------------------------------------------
# 3. join_team
# ---------------------------------------------------------------------------

def test_join_team_creates_and_preserves_existing_keys(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    cfg_path = repo / ".ops" / "fractalpus.local.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "paths": {"worktree_root": "D:/worktrees"},
                "custom_flag": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    result = join_team("Alice-Dev", repo)
    assert result["handle"] == "Alice-Dev"
    assert result["branch_prefix"] == "swarm/Alice-Dev/"
    assert result["joined_utc"].endswith("Z")
    assert Path(result["config_path"]) == cfg_path

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["paths"] == {"worktree_root": "D:/worktrees"}
    assert saved["custom_flag"] is True
    assert saved["team"] == {
        "handle": "Alice-Dev",
        "branch_prefix": "swarm/Alice-Dev/",
        "joined_utc": result["joined_utc"],
    }
    # No leftover atomic temp files
    assert list(cfg_path.parent.glob("*.tmp")) == []


def test_join_team_rejects_unignored_repo(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", gitignore="")
    with pytest.raises(TeamSecurityError):
        join_team("alice", repo)
    assert not (repo / ".ops" / "fractalpus.local.json").exists()


# ---------------------------------------------------------------------------
# 4. globs_overlap
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("src/api/auth.py", "src/api/auth.py", True),
        ("src/api/auth.py", "src/api/users.py", False),
        ("src/", "src/api/auth.py", True),
        ("src/a/", "src/a/b/", True),
        ("src/a/", "src/b/", False),
        ("src/**/*.py", "src/api/v1/auth.py", True),
        ("src/**/*.py", "tests/test_auth.py", False),
        ("src/*.py", "src/app.py", True),
        ("src/?.py", "src/a.py", True),
        ("src/?.py", "src/ab.py", False),
        ("src/[ab].py", "src/a.py", True),
        ("src/[ab].py", "src/c.py", False),
        ("src/[a-c].py", "src/[b-d].py", True),
        ("src/[a-c].py", "src/[d-f].py", False),
    ],
)
def test_globs_overlap_and_symmetry(a: str, b: str, expected: bool) -> None:
    assert globs_overlap(a, b) is expected
    assert globs_overlap(b, a) is expected


@pytest.mark.parametrize("bad", ["../secret.py", "src/../etc/passwd", "a/b/.."])
def test_globs_overlap_rejects_traversal(bad: str) -> None:
    with pytest.raises(TeamSecurityError):
        globs_overlap(bad, "src/a.py")
    with pytest.raises(TeamSecurityError):
        globs_overlap("src/a.py", bad)


# ---------------------------------------------------------------------------
# 5. InMemoryLeaseStore lease lifecycle
# ---------------------------------------------------------------------------

def test_inmemory_lease_monotonic_token_after_expiry_and_no_block() -> None:
    store = InMemoryLeaseStore()
    rec1 = acquire_lease(store, issue=101, holder="Alice", globs=["src/api/"], ttl_seconds=60, now=T0)
    assert rec1.fencing_token == 1

    # Active conflict blocks another human (case-insensitive check)
    with pytest.raises(LeaseConflictError) as exc_info:
        acquire_lease(
            store,
            issue=102,
            holder="Bob",
            globs=["src/api/auth.py"],
            ttl_seconds=60,
            now=T0 + timedelta(seconds=30),
        )
    assert len(exc_info.value.conflicts) == 1
    assert exc_info.value.conflicts[0].issue == 101

    # Expired lease does NOT block Bob
    after_expiry = T0 + timedelta(seconds=61)
    rec2 = acquire_lease(store, issue=102, holder="Bob", globs=["src/api/auth.py"], ttl_seconds=60, now=after_expiry)
    assert rec2.fencing_token == 1

    # Re-acquiring same issue after expiry increments fencing_token monotonically
    rec3 = acquire_lease(store, issue=101, holder="Alice", globs=["docs/"], ttl_seconds=60, now=after_expiry)
    assert rec3.fencing_token == 2


def test_inmemory_lease_renew_release_ownership_and_fencing() -> None:
    store = InMemoryLeaseStore()
    rec = acquire_lease(store, issue=201, holder="Alice", globs=["src/"], ttl_seconds=60, now=T0)

    # Cross-human renew / release -> TeamSecurityError
    with pytest.raises(TeamSecurityError):
        renew_lease(store, issue=201, holder="Bob", ttl_seconds=120, now=T0)
    with pytest.raises(TeamSecurityError):
        release_lease(store, issue=201, holder="Bob")

    # Stale fencing token -> LeaseConflictError
    with pytest.raises(LeaseConflictError):
        renew_lease(store, issue=201, holder="Alice", ttl_seconds=120, fencing_token=99, now=T0)
    with pytest.raises(LeaseConflictError):
        release_lease(store, issue=201, holder="Alice", fencing_token=99)

    # Case-insensitive holder matching succeeds
    renewed = renew_lease(
        store,
        issue=201,
        holder="alice",
        ttl_seconds=180,
        fencing_token=rec.fencing_token,
        now=T0 + timedelta(seconds=10),
    )
    assert renewed.fencing_token == rec.fencing_token
    assert renewed.ttl_seconds == 180

    assert release_lease(store, issue=201, holder="ALICE", fencing_token=rec.fencing_token) is True
    assert lease_status(store, include_expired=True, now=T0) == []


def test_lease_status_filtering_and_sorting() -> None:
    store = InMemoryLeaseStore(
        [
            _make_record(issue=30, holder="Alice", fencing_token=2, ttl_seconds=3600, now=T0),
            _make_record(issue=10, holder="Bob", fencing_token=1, ttl_seconds=3600, now=T0),
            _make_record(issue=20, holder="alice", fencing_token=1, ttl_seconds=10, now=T0),
        ]
    )
    mid = T0 + timedelta(seconds=60)
    active = lease_status(store, now=mid)
    assert [r.issue for r in active] == [10, 30]

    alice_all = lease_status(store, holder="ALICE", include_expired=True, now=mid)
    assert [r.issue for r in alice_all] == [20, 30]

    only_10 = lease_status(store, issue=10, now=mid)
    assert [r.issue for r in only_10] == [10]


# ---------------------------------------------------------------------------
# 6. GitHubLeaseStore with mock runner
# ---------------------------------------------------------------------------

def test_github_lease_store_roundtrip_and_skips_malformed() -> None:
    comments_by_issue: dict[int, list[dict[str, Any]]] = {
        42: [
            {"id": 1001, "body": "<!-- fractalpus:lease {not-valid-json} -->\n- malformed"},
            {"id": 1002, "body": '<!-- fractalpus:lease {"issue":42} -->\n- missing keys'},
        ]
    }
    next_id = 2000

    def mock_runner(args: list[str], stdin_text: str | None = None) -> str:
        nonlocal next_id
        # List open issues
        if args[0] == "api" and "issues?state=open" in args[1]:
            issues = [{"number": num, "comments": len(cs)} for num, cs in comments_by_issue.items()]
            return json.dumps([issues])
        # List comments for an issue
        if args[0] == "api" and "/comments?per_page=" in args[1]:
            num = int(args[1].split("/issues/")[1].split("/comments")[0])
            return json.dumps([comments_by_issue.get(num, [])])
        # Create comment
        if args[0] == "api" and "-X" in args and "POST" in args:
            num = int(args[1].split("/issues/")[1].split("/comments")[0])
            body = json.loads(stdin_text or "{}")["body"]
            next_id += 1
            comments_by_issue.setdefault(num, []).append({"id": next_id, "body": body})
            return json.dumps({"id": next_id})
        # Update comment
        if args[0] == "api" and "-X" in args and "PATCH" in args:
            cid = int(args[1].split("/issues/comments/")[1])
            body = json.loads(stdin_text or "{}")["body"]
            for cs in comments_by_issue.values():
                for c in cs:
                    if c["id"] == cid:
                        c["body"] = body
                        return json.dumps({"id": cid})
            raise AssertionError(f"comment_id {cid} not found")
        # Delete comment
        if args[0] == "api" and "-X" in args and "DELETE" in args:
            cid = int(args[1].split("/issues/comments/")[1])
            for num, cs in comments_by_issue.items():
                comments_by_issue[num] = [c for c in cs if c["id"] != cid]
            return ""
        raise AssertionError(f"Unexpected gh command: {args}")

    store = GitHubLeaseStore("octo/repo", runner=mock_runner)

    # Malformed / missing-key markers are safely skipped
    assert store.list_leases() == []

    # Create
    rec = _make_record(issue=42, holder="Alice", globs=("src/",), fencing_token=1, now=T0)
    created = store.upsert_lease(rec)
    assert created.comment_id == 2001
    listed = store.list_leases()
    assert len(listed) == 1
    assert listed[0].holder == "Alice"
    assert listed[0].comment_id == 2001

    # Update
    updated_rec = _make_record(
        issue=42,
        holder="Alice",
        globs=("src/core/",),
        fencing_token=1,
        ttl_seconds=7200,
        now=T0,
        comment_id=created.comment_id,
    )
    updated = store.upsert_lease(updated_rec)
    assert updated.comment_id == 2001
    assert store.list_leases()[0].globs == ("src/core/",)

    # Delete
    assert store.delete_lease(42, holder="alice") is True
    assert store.list_leases() == []


# ---------------------------------------------------------------------------
# 7. compute_team_branch
# ---------------------------------------------------------------------------

def test_compute_team_branch_prefix_idempotent_and_rejects_hijack() -> None:
    assert compute_team_branch("feat/auth", handle="Alice") == "swarm/Alice/feat/auth"
    assert compute_team_branch("swarm/alice/feat/auth", handle="Alice") == "swarm/Alice/feat/auth"

    with pytest.raises(TeamSecurityError):
        compute_team_branch("swarm/Bob/feat/auth", handle="Alice")


@pytest.mark.parametrize(
    "bad_slug",
    [
        "",
        "   ",
        "feat..auth",
        "feat auth",
        "feat~1",
        "feat^2",
        "feat:bar",
        "feat?",
        "feat*",
        "feat[0]",
        "feat.lock",
        "feat.",
        "/leading",
        "trailing/",
    ],
)
def test_compute_team_branch_rejects_invalid_ref_slugs(bad_slug: str) -> None:
    with pytest.raises(TeamSecurityError):
        compute_team_branch(bad_slug, handle="Alice")


# ---------------------------------------------------------------------------
# 8. CLI end-to-end (fractalpus_cli.main)
# ---------------------------------------------------------------------------

def test_cli_team_end_to_end_exit_codes_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    mem_store = InMemoryLeaseStore()
    monkeypatch.setattr(tc, "GitHubLeaseStore", lambda *_a, **_kw: mem_store)

    def run_cli(*argv: str) -> tuple[int, dict[str, Any]]:
        rc = fcli.main(list(argv))
        out = capsys.readouterr().out
        return rc, json.loads(out)

    # join -> 0
    rc, payload = run_cli("team", "join", "--handle", "Alice", "--repo", str(repo), "--json")
    assert rc == EXIT_OK
    assert payload["ok"] is True
    assert payload["handle"] == "Alice"

    # branch -> 0
    rc, payload = run_cli("team", "branch", "--slug", "fix-bug", "--repo", str(repo), "--json")
    assert rc == EXIT_OK
    assert payload["branch"] == "swarm/Alice/fix-bug"

    # branch hijack -> 2
    rc, payload = run_cli("team", "branch", "--slug", "swarm/Bob/fix-bug", "--repo", str(repo), "--json")
    assert rc == EXIT_COLLISION_OR_SECURITY
    assert payload["ok"] is False

    # lease with --glob and --ttl 60m -> 0
    rc, payload = run_cli(
        "team", "lease",
        "--issue", "50",
        "--glob", "src/api/",
        "--ttl", "60m",
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_OK
    assert payload["lease"]["ttl_seconds"] == 3600
    token = payload["lease"]["fencing_token"]

    # lease conflict by another human -> 2
    rc, payload = run_cli(
        "team", "lease",
        "--issue", "51",
        "--globs", "src/api/auth.py",
        "--ttl", "3600",
        "--handle", "Bob",
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_COLLISION_OR_SECURITY
    assert payload["error_type"] == "LeaseConflictError"

    # lease missing globs -> 1
    rc, payload = run_cli(
        "team", "lease",
        "--issue", "52",
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_ERROR
    assert payload["ok"] is False

    # renew with --ttl 3600 -> 0
    rc, payload = run_cli(
        "team", "renew",
        "--issue", "50",
        "--ttl", "3600",
        "--fencing-token", str(token),
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_OK
    assert payload["lease"]["fencing_token"] == token

    # status -> 0
    rc, payload = run_cli(
        "team", "status",
        "--issue", "50",
        "--handle", "alice",
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_OK
    assert len(payload["leases"]) == 1

    # release -> 0
    rc, payload = run_cli(
        "team", "release",
        "--issue", "50",
        "--fencing-token", str(token),
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_OK
    assert payload["released"] is True

    # release missing lease -> 1
    rc, payload = run_cli(
        "team", "release",
        "--issue", "999",
        "--repo", str(repo),
        "--github-repo", "octo/repo",
        "--json",
    )
    assert rc == EXIT_ERROR
    assert payload["ok"] is False
