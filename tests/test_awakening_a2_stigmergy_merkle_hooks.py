"""Behavioral tests for Awakening A2 Stigmergy + Merkle Provenance hooks."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import time

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus import blackboard_g1  # noqa: E402
from fractalpus import pheromones  # noqa: E402
from fractalpus import stigmergic_board as sb  # noqa: E402
from fractalpus.merkle_provenance import verify_ledger_file  # noqa: E402
from fractalpus.stigmergic_board import StigmergicBoard, resolve_shared_board_dir  # noqa: E402
from hooks import dogfood_telemetry_hook, post_tool_use  # noqa: E402


def _make_sibling_worktrees(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a realistic main repo `.git` and two linked worktrees sharing commondir."""
    common_git = tmp_path / "repo" / ".git"
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    wt_a_git = common_git / "worktrees" / "wt_a"
    wt_b_git = common_git / "worktrees" / "wt_b"
    for d in (common_git, wt_a_git, wt_b_git, wt_a / ".ops", wt_b / ".ops"):
        d.mkdir(parents=True, exist_ok=True)
    (wt_a / ".git").write_text(f"gitdir: {wt_a_git}\n", encoding="utf-8")
    (wt_b / ".git").write_text(f"gitdir: {wt_b_git}\n", encoding="utf-8")
    (wt_a_git / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_b_git / "commondir").write_text("../..\n", encoding="utf-8")
    return wt_a, wt_b, common_git / "fractalpus_stigmergy"


def test_post_tool_use_done_edit_shell_merkle_and_stigmergy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_STIGMERGY_DIR", raising=False)
    wt_a, wt_b, shared_dir = _make_sibling_worktrees(tmp_path)
    assert resolve_shared_board_dir(repo_path=wt_a) == shared_dir.resolve()
    assert resolve_shared_board_dir(repo_path=wt_b) == shared_dir.resolve()

    # 1. Completed DONE.json write
    done_path = wt_a / ".ops" / "lanes" / "lane-1" / "DONE.json"
    done_path.parent.mkdir(parents=True, exist_ok=True)
    done_payload = {
        "slot": "lane-1",
        "level": "L3",
        "role": "author",
        "terminal_status": "completed",
        "conversation_id": "cid-worker-1",
        "parent_conversation_id": "cid-parent-1",
        "summary": "Shipped feature safely",
    }
    done_path.write_text(json.dumps(done_payload), encoding="utf-8")
    notified: list[tuple[str, str]] = []
    dispatched = post_tool_use.handle_post_tool_use(
        {
            "tool_name": "write_file",
            "tool_input": {"Path": str(done_path)},
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-1",
        },
        notify_fn=lambda cid, msg: notified.append((cid, msg)),
    )
    assert dispatched is True
    assert len(notified) == 1 and notified[0][0] == "cid-parent-1"

    # 2. Failed/blocked DONE.json write
    blocked_done = wt_a / ".ops" / "lanes" / "lane-2" / "DONE.json"
    blocked_done.parent.mkdir(parents=True, exist_ok=True)
    blocked_done.write_text(
        json.dumps({
            "slot": "lane-2",
            "terminal_status": "blocked",
            "conversation_id": "cid-worker-2",
            "blocker": "waiting on schema migration",
        }),
        encoding="utf-8",
    )
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "write_file",
            "tool_input": {"Path": str(blocked_done)},
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-2",
        },
        notify_fn=lambda cid, msg: None,
    )

    # 3. Normal file edit
    target_file = wt_a / "hooks" / "sample.py"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    file_bytes = b"VALUE = 42\n"
    target_file.write_bytes(file_bytes)
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {"Path": str(target_file)},
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-3",
        }
    )

    # 4. Passing pytest shell command
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "pytest -q tests/test_sample.py"},
            "exit_code": 0,
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-4",
        }
    )

    # 5. Passing gh pr create command
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "gh pr create --title feat-test"},
            "exit_code": 0,
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-5",
        }
    )

    # 6. Failing shell command
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "pytest -q tests/test_broken.py"},
            "exit_code": 1,
            "stderr": "AssertionError: boom",
            "cwd": str(wt_a),
            "conversation_id": "cid-worker-6",
        }
    )

    # Verify Merkle provenance ledger integrity
    ledger_path = wt_a / ".ops" / "merkle_provenance.jsonl"
    assert ledger_path.is_file()
    verification = verify_ledger_file(ledger_path)
    assert verification.valid is True, f"Ledger invalid: {verification.reason}"
    assert verification.entry_count == 6

    lines = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    edit_entry = lines[2]
    assert edit_entry["payload"]["tool_name"] == "edit_file"
    assert edit_entry["payload"]["target_sha256"] == hashlib.sha256(file_bytes).hexdigest()

    # Verify 1-byte tamper breaks Merkle verification
    tampered_path = tmp_path / "tampered_ledger.jsonl"
    raw = ledger_path.read_text(encoding="utf-8")
    tampered = raw.replace("Shipped feature safely", "Shipped feature safelz", 1)
    assert tampered != raw
    tampered_path.write_text(tampered, encoding="utf-8")
    assert verify_ledger_file(tampered_path).valid is False

    # Verify sibling worktree wt_b sees all pheromones deposited by wt_a
    board_b = StigmergicBoard(repo_path=wt_b)
    all_attracts = board_b.recall(kind="attract")
    all_repels = board_b.recall(kind="repel")
    attract_scopes = {p.scope for p in all_attracts}
    repel_scopes = {p.scope for p in all_repels}

    assert "done/lane-1" in attract_scopes
    assert "git/pr" in attract_scopes
    assert any("test_sample.py" in s for s in attract_scopes)
    assert "done/lane-2" in repel_scopes
    assert any("test_broken.py" in s for s in repel_scopes)


def test_post_tool_use_secret_redaction_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board_dir = tmp_path / "shared_board"
    monkeypatch.setenv("FRACTALPUS_STIGMERGY_DIR", str(board_dir))
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    secret_sk = "sk-" + "1234567890abcdefghijklmnop"
    secret_ghp = "ghp_" + "1234567890abcdefghijklmnopQRST"
    secret_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"

    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {
                "CommandLine": (
                    f"curl -H 'Authorization: {secret_bearer}' "
                    f"--token {secret_sk} --gh {secret_ghp}"
                )
            },
            "exit_code": 1,
            "stderr": f"failed with {secret_sk} and {secret_ghp}",
            "cwd": str(tmp_path),
            "conversation_id": "cid-sec",
        }
    )

    ledger_text = (ops_dir / "merkle_provenance.jsonl").read_text(encoding="utf-8")
    assert secret_sk not in ledger_text
    assert secret_ghp not in ledger_text
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in ledger_text
    assert verify_ledger_file(ops_dir / "merkle_provenance.jsonl").valid is True

    board = StigmergicBoard(board_dir=board_dir)
    repels = board.recall(kind="repel")
    assert len(repels) >= 1
    combined = json.dumps([p.to_dict() for p in repels])
    assert secret_sk not in combined
    assert secret_ghp not in combined
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in combined

    # Fail-open when board dir is an unwriteable regular file
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("x", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_STIGMERGY_DIR", str(blocker_file))
    assert (
        post_tool_use.handle_post_tool_use(
            {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "pytest -q tests/test_x.py"},
                "exit_code": 1,
                "cwd": str(tmp_path),
            }
        )
        is False
    )


def test_post_tool_use_warm_latency_under_30ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board_dir = tmp_path / "shared_board"
    monkeypatch.setenv("FRACTALPUS_STIGMERGY_DIR", str(board_dir))
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")

    # Warm up lazy imports & SQLite WAL cache
    post_tool_use.handle_post_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {"Path": str(target)},
            "cwd": str(tmp_path),
            "conversation_id": "cid-warm",
        }
    )

    samples_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        post_tool_use.handle_post_tool_use(
            {
                "tool_name": "edit_file",
                "tool_input": {"Path": str(target)},
                "cwd": str(tmp_path),
                "conversation_id": "cid-warm",
            }
        )
        samples_ms.append((time.perf_counter() - t0) * 1000.0)

    median_ms = sorted(samples_ms)[len(samples_ms) // 2]
    assert median_ms < 30.0, f"post_tool_use warm median too slow: {median_ms:.2f}ms ({samples_ms})"


def test_dogfood_pre_senses_cross_worktree_repel_respects_ttl_and_post_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("FRACTALPUS_STIGMERGY_DIR", raising=False)
    wt_a, wt_b, _ = _make_sibling_worktrees(tmp_path)
    board_a = StigmergicBoard(repo_path=wt_a)

    # Active repel from sibling worktree wt_a
    board_a.post(
        kind="repel",
        scope="hooks/target_file.py",
        summary="Flaky lock contention on Windows",
        author_cid="cid-wt-a",
        ttl_seconds=3600.0,
    )
    # Expired repel (FadeMem TTL elapsed)
    board_a.post(
        kind="repel",
        scope="hooks/target_file.py",
        summary="STALE EXPIRED HAZARD",
        author_cid="cid-wt-a",
        created_at=time.time() - 120.0,
        ttl_seconds=10.0,
    )

    # Warm-up sense
    _ = dogfood_telemetry_hook.sense_stigmergy_advisories(
        "edit_file",
        {"Path": str(wt_b / "hooks" / "target_file.py")},
        workspace=str(wt_b),
    )

    # Warm latency check (< 25ms)
    samples_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        hits = dogfood_telemetry_hook.sense_stigmergy_advisories(
            "edit_file",
            {"Path": str(wt_b / "hooks" / "target_file.py")},
            workspace=str(wt_b),
        )
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(hits) == 1
        assert "Flaky lock contention" in hits[0]["summary"]
        assert "STALE EXPIRED HAZARD" not in hits[0]["summary"]

    median_ms = sorted(samples_ms)[len(samples_ms) // 2]
    assert median_ms < 25.0, f"dogfood pre sense warm median too slow: {median_ms:.2f}ms ({samples_ms})"

    # End-to-end --event pre output check
    pre_event = {
        "tool_name": "edit_file",
        "tool_input": {"Path": str(wt_b / "hooks" / "target_file.py")},
        "cwd": str(wt_b),
        "conversation_id": "cid-wt-b",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(pre_event)))
    rc = dogfood_telemetry_hook.main(["--event", "pre"])
    assert rc == 0
    out_line = capsys.readouterr().out.strip()
    out_json = json.loads(out_line)
    ctx = out_json.get("additionalContext", "")
    assert "[STIGMERGY repel scope=hooks/target_file.py]" in ctx
    assert "Flaky lock contention" in ctx
    assert "STALE EXPIRED HAZARD" not in ctx

    # End-to-end --event post publishes secret-redacted repel pheromone on error
    secret_sk = "sk-" + "abcdefghijklmnopqrstuvwxyz1234"
    post_event = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": f"pytest tests/test_fail.py --key={secret_sk}"},
        "status": "error",
        "exit_code": 2,
        "cwd": str(wt_b),
        "conversation_id": "cid-wt-b",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(post_event)))
    rc_post = dogfood_telemetry_hook.main(["--event", "post"])
    assert rc_post == 0

    repels_seen_by_a = board_a.recall(kind="repel")
    matching = [p for p in repels_seen_by_a if "test_fail.py" in p.scope]
    assert len(matching) >= 1
    assert secret_sk not in matching[0].summary


def test_ts11_canonical_secret_detection_unification() -> None:
    assert pheromones.sanitize_public_text is sb.sanitize_public_text
    assert pheromones.LeakageError is sb.LeakageError
    assert not hasattr(pheromones, "_SECRET_PATTERNS")

    for sample in (
        "sk-" + "1234567890abcdefghijklmnop",
        "ghp_" + "1234567890abcdefghijklmnopQRST",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
    ):
        with pytest.raises(sb.PrivacyViolationError):
            sb.validate_no_secrets(sample)
        redacted = pheromones.sanitize_public_text(f"val={sample}")
        assert sample not in redacted

    # Confirm blackboard_g1 interoperates with canonical sanitize_public_text
    assert blackboard_g1.sanitize_public_text is sb.sanitize_public_text
