"""Behavioral tests for the Counterfactual Negative-Ledger Antibody Compiler (#2099)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from fractalpus.autophagy.antibody_compiler import (
    VERDICT_ALLOW,
    VERDICT_BLOCK,
    VERDICT_WARN,
    check_launch_candidate,
    check_pr_diff,
    compile_antibodies,
    compute_diff_hash,
    is_antibody_expired,
    load_antibody_store,
    main,
    normalize_patch_tokens,
    parse_negative_ledger,
    validate_safe_regex,
)


def _write_ledger(path: Path, lines: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = []
    for item in lines:
        if isinstance(item, str):
            rendered.append(item)
        else:
            rendered.append(json.dumps(item, sort_keys=True))
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


def test_parse_negative_ledger_handles_missing_and_malformed(tmp_path: Path) -> None:
    missing_reverts, missing_total = parse_negative_ledger(tmp_path / "missing.jsonl")
    assert missing_reverts == []
    assert missing_total == 0

    ledger = tmp_path / "negative_ledger.jsonl"
    _write_ledger(
        ledger,
        [
            "{not valid json",
            "[]",
            {"event": "PROMOTE", "diff_hash": "abc"},
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-001",
                "diff_hash": "deadbeef",
                "reason": "broke latency SLO",
            },
            {
                "action": "auto_revert",
                "receipt_id": "rcpt-002",
                "owned_files": ["fractalpus/foo.py"],
                "mutation_operator": "inline_cache",
                "reason": "caused memory leak",
            },
        ],
    )
    reverts, total = parse_negative_ledger(ledger)
    assert total == 3  # 3 valid JSON dicts
    assert len(reverts) == 2
    assert {r["receipt_id"] for r in reverts} == {"rcpt-001", "rcpt-002"}


def test_compile_idempotent_deduplication_and_persistence(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "negative_ledger.jsonl"
    store = tmp_path / "antibodies.json"

    receipt = {
        "event": "AUTO_REVERT",
        "receipt_id": "rcpt-dup-1",
        "diff_hash": "sha256-same-diff",
        "owned_files": ["fractalpus/rsi/lineage.py"],
        "mutation_operator": "prune_retry_loop",
        "reason": "caused silent drop under transient 429",
        "reverted_at": "2026-06-01T10:00:00Z",
        "expires_at": "2026-06-15T10:00:00Z",
        "scope_repo": "josh-p-dev/Fractalpus",
    }
    receipt_dup = dict(receipt, receipt_id="rcpt-dup-2", reverted_at="2026-06-01T11:00:00Z")
    _write_ledger(ledger, [receipt, receipt_dup])

    res1 = compile_antibodies(ledger, store, now=now)
    assert res1.compiled_count == 1
    assert res1.deduplicated_count == 1
    assert res1.active_count == 1
    assert res1.expired_count == 0
    assert res1.antibodies[0].receipt_count == 2
    assert res1.antibodies[0].source_receipt_id == "rcpt-dup-2"
    assert len(res1.antibodies[0].source_receipt_digest) == 64

    # Re-compiling the same ledger is idempotent and does not bloat the store
    res2 = compile_antibodies(ledger, store, now=now)
    assert res2.compiled_count == 1
    loaded = load_antibody_store(store)
    assert len(loaded) == 1
    assert loaded[0].antibody_id == res1.antibodies[0].antibody_id
    assert loaded[0].receipt_count == 2


def test_reason_and_expiry_skip_stale_antibodies(tmp_path: Path) -> None:
    now = datetime(2026, 6, 20, 0, 0, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "negative_ledger.jsonl"
    store = tmp_path / "antibodies.json"

    _write_ledger(
        ledger,
        [
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-expired",
                "diff_hash": "old-hash-123",
                "reason": "stale dead end",
                "reverted_at": "2026-05-01T00:00:00Z",
                "expires_at": "2026-05-15T00:00:00Z",
            },
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-active",
                "diff_hash": "fresh-hash-456",
                "reason": "still active dead end",
                "reverted_at": "2026-06-18T00:00:00Z",
                "expires_at": "2026-07-02T00:00:00Z",
            },
        ],
    )

    compiled = compile_antibodies(ledger, store, now=now)
    assert compiled.active_count == 1
    assert compiled.expired_count == 1

    # Expired hash must be ALLOWED and counted in expired_skipped_count
    verdict_old = check_launch_candidate(
        diff_hash="old-hash-123",
        store_path=store,
        now=now,
    )
    assert verdict_old.verdict == VERDICT_ALLOW
    assert verdict_old.expired_skipped_count == 1
    assert verdict_old.checked_count == 1

    # Active hash must be BLOCKED with counterfactual explanation
    verdict_fresh = check_launch_candidate(
        diff_hash="fresh-hash-456",
        store_path=store,
        now=now,
    )
    assert verdict_fresh.verdict == VERDICT_BLOCK
    assert len(verdict_fresh.matches) == 1
    assert verdict_fresh.matches[0].match_kind == "diff_hash"
    assert "still active dead end" in verdict_fresh.matches[0].explanation
    assert not is_antibody_expired(compiled.antibodies[0], now=now - timedelta(days=60))


def test_patch_signature_file_glob_operator_and_scope_repo(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "negative_ledger.jsonl"
    store = tmp_path / "antibodies.json"

    reverted_diff = (
        "--- a/fractalpus/autophagy/example.py\n"
        "+++ b/fractalpus/autophagy/example.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-def compute(x):\n"
        "+def compute(x):  # removed guard\n"
        "+    return x / 0\n"
    )
    _write_ledger(
        ledger,
        [
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-sig",
                "diff_text": reverted_diff,
                "owned_files": ["fractalpus/autophagy/*.py"],
                "mutation_operator": "remove_zero_guard",
                "reason": "ZeroDivisionError in prod",
                "reverted_at": "2026-06-01T10:00:00Z",
                "scope_repo": "josh-p-dev/Fractalpus",
            }
        ],
    )
    compile_antibodies(ledger, store, now=now)

    # Whitespace/comment-altered variant still matches via normalized patch_signature
    reformatted_diff = (
        "--- a/fractalpus/autophagy/example.py\n"
        "+++ b/fractalpus/autophagy/example.py\n"
        "@@ -10,2 +10,2 @@\n"
        "-def compute(x):\n"
        "+def compute(x):   # different comment\n"
        "+    return   x / 0\n"
    )
    assert compute_diff_hash(reformatted_diff) != compute_diff_hash(reverted_diff)
    assert normalize_patch_tokens(reformatted_diff) == normalize_patch_tokens(reverted_diff)

    v_diff = check_pr_diff(
        reformatted_diff,
        scope_repo="josh-p-dev/Fractalpus",
        store_path=store,
        now=now,
    )
    assert v_diff.verdict == VERDICT_BLOCK
    assert v_diff.matches[0].match_kind == "patch_signature"

    # File glob + mutation operator match
    v_glob = check_launch_candidate(
        owned_files=["fractalpus/autophagy/other.py"],
        mutation_operator="remove_zero_guard",
        scope_repo="josh-p-dev/Fractalpus",
        store_path=store,
        now=now,
    )
    assert v_glob.verdict == VERDICT_BLOCK
    assert v_glob.matches[0].match_kind == "file_operator"
    assert v_glob.matches[0].evidence["matched_files"] == ["fractalpus/autophagy/other.py"]

    # Different scope_repo must NOT be blocked
    v_other_repo = check_launch_candidate(
        owned_files=["fractalpus/autophagy/other.py"],
        mutation_operator="remove_zero_guard",
        scope_repo="other-org/unrelated-repo",
        store_path=store,
        now=now,
    )
    assert v_other_repo.verdict == VERDICT_ALLOW


def test_redos_guard_rejects_catastrophic_regex_and_allows_safe_regex(tmp_path: Path) -> None:
    assert validate_safe_regex(r"(a+)+$") is None
    assert validate_safe_regex(r"(.*)*x") is None
    assert validate_safe_regex(r"([a-z]+)\1") is None
    assert validate_safe_regex("a" * 300) is None
    assert validate_safe_regex(r"os\.system\(") is not None

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "negative_ledger.jsonl"
    store = tmp_path / "antibodies.json"
    _write_ledger(
        ledger,
        [
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-redos",
                "regex_pattern": r"(a+)+$",
                "reason": "unsafe regex only",
                "reverted_at": "2026-06-01T10:00:00Z",
            },
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-safe-re",
                "regex_pattern": r"subprocess\.Popen\(.*shell=True",
                "severity": "WARN",
                "reason": "avoid shell=True in Popen",
                "reverted_at": "2026-06-01T10:00:00Z",
            },
        ],
    )
    res = compile_antibodies(ledger, store, now=now)
    assert res.compiled_count == 1
    assert res.skipped_malformed == 1

    v = check_pr_diff(
        "+subprocess.Popen('echo hi', shell=True)\n",
        store_path=store,
        now=now,
    )
    assert v.verdict == VERDICT_WARN
    assert v.matches[0].match_kind == "regex"


def test_cli_compile_and_check_roundtrip(tmp_path: Path, capsys) -> None:
    ledger = tmp_path / "negative_ledger.jsonl"
    store = tmp_path / "antibodies.json"
    diff_file = tmp_path / "candidate.diff"

    diff_body = (
        "--- a/fractalpus/sample.py\n"
        "+++ b/fractalpus/sample.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        "+x = 999\n"
    )
    diff_file.write_text(diff_body, encoding="utf-8")
    _write_ledger(
        ledger,
        [
            {
                "event": "AUTO_REVERT",
                "receipt_id": "rcpt-cli-1",
                "diff_text": diff_body,
                "reason": "cli regression",
            }
        ],
    )

    rc_compile = main(["compile", "--ledger", str(ledger), "--store", str(store), "--json"])
    assert rc_compile == 0
    compile_out = json.loads(capsys.readouterr().out)
    assert compile_out["compiled_count"] == 1

    rc_block = main(["check", "--store", str(store), "--diff-file", str(diff_file), "--json"])
    assert rc_block == 2
    block_out = json.loads(capsys.readouterr().out)
    assert block_out["verdict"] == VERDICT_BLOCK

    rc_allow = main(["check", "--store", str(store), "--diff-hash", "clean-hash", "--json"])
    assert rc_allow == 0
    allow_out = json.loads(capsys.readouterr().out)
    assert allow_out["verdict"] == VERDICT_ALLOW
