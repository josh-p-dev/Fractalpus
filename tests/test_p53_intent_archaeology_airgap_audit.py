"""Behavioral tests for Bucket-A airgap redaction, drift audit pipeline, and session trigger dedup."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from fractalpus.intent_archaeology.airgap import (
    AIRGAP_EXCLUDE_ENTRY,
    AIRGAP_REL_DIR,
    AirgapViolationError,
    assert_public_plan_airgap,
    ensure_airgap_exclude,
    scrub_payload_secrets_and_paths,
    scrub_secrets_and_paths,
    verify_public_plan_airgap,
)
from fractalpus.intent_archaeology.audit_pipeline import (
    AUDIT_REPORT_JSON_FILENAME,
    INTENT_GAP_REPORT_FILENAME,
    EvidenceReceiptV1,
    RecoveredRequirementV1,
    VerdictState,
    chunk_prompts_lossless,
    run_audit_pipeline,
    summarize_repo_goal_drift,
    verify_audit_receipts,
)
from fractalpus.intent_archaeology.harvesters import HarvestedPromptV1
from fractalpus.recover_intent.session_trigger import (
    AUTO_TRIGGER_LOCK_REL_PATH,
    evaluate_and_trigger_recover_intent,
    maybe_trigger_recover_intent_on_session_start,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _synth_openrouter_secret() -> str:
    return "".join(["sk", "-", "or", "-", "v1", "-", "a1b2c3d4e5f6g7h8i9j0"])  # noqa: FLY002


def _synth_github_token() -> str:
    return "".join(["ghp", "_", "ZyXwVuTsRqPoNmLkJiHg"])  # noqa: FLY002


def _synth_posix_home() -> str:
    return "/" + "/".join(["home", "synthetic_dev", "workspace", "notes.txt"])  # noqa: FLY002


def _synth_windows_home() -> str:
    return "\\".join(["C:", "Users", "synthetic_dev", "Documents", "secret.txt"])  # noqa: FLY002


def _init_git_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.email", "test@example.invalid"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.name", "Test Bot"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def _make_prompt(pid: str, text: str, harness: str = "codex") -> HarvestedPromptV1:
    return HarvestedPromptV1(
        prompt_id=pid,
        source_harness=harness,
        session_id=f"sess-{pid}",
        timestamp_utc="2026-12-30T00:00:00Z",
        text=text,
        repo_root="demo-repo",
        char_len=len(text),
        redactions_applied=0,
    )


# ---------------------------------------------------------------------------
# 1. Airgap redaction & fail-closed lock
# ---------------------------------------------------------------------------


def test_scrub_secrets_and_paths_redacts_tokens_and_home_paths() -> None:
    secret_or = _synth_openrouter_secret()
    secret_gh = _synth_github_token()
    posix_home = _synth_posix_home()
    win_home = _synth_windows_home()

    raw = f"Use {secret_or} and {secret_gh} from {posix_home} or {win_home}"
    cleaned, count = scrub_secrets_and_paths(raw)

    assert count >= 4
    assert secret_or not in cleaned
    assert secret_gh not in cleaned
    assert "synthetic_dev" not in cleaned
    assert "<USER_HOME>" in cleaned


def test_scrub_payload_secrets_and_paths_preserves_container_types() -> None:
    secret_or = _synth_openrouter_secret()
    posix_home = _synth_posix_home()
    payload = {
        "nested_list": [f"key={secret_or}", "clean"],
        "nested_tuple": (f"path={posix_home}", 42),
        "nested_set": {f"tok={_synth_github_token()}"},
        "inner": {f"k-{secret_or}": f"v-{posix_home}"},
    }

    scrubbed, total = scrub_payload_secrets_and_paths(payload)

    assert total >= 4
    assert isinstance(scrubbed, dict)
    assert isinstance(scrubbed["nested_list"], list)
    assert isinstance(scrubbed["nested_tuple"], tuple)
    assert isinstance(scrubbed["nested_set"], set)
    assert secret_or not in json.dumps(
        {
            "list": scrubbed["nested_list"],
            "tuple": list(scrubbed["nested_tuple"]),
            "set": list(scrubbed["nested_set"]),
            "inner": scrubbed["inner"],
        }
    )
    assert "synthetic_dev" not in str(scrubbed["nested_tuple"])
    assert "synthetic_dev" not in str(scrubbed["inner"])


def test_verify_and_assert_public_plan_airgap_rejects_leaks_and_passes_clean() -> None:
    raw_prompt = (
        "Please stop ignoring our strict fail-closed verification gate whenever "
        "the pipeline encounters missing evidence receipts in production runs."
    )
    clean_blueprint = {
        "title": "Enforce fail-closed receipt validation",
        "summary": "Add deterministic bounds checking for code references before publishing reports.",
    }
    clean_verdict = verify_public_plan_airgap(clean_blueprint, [raw_prompt])
    assert clean_verdict.ok
    assert assert_public_plan_airgap(clean_blueprint, [raw_prompt]).ok

    secret_verdict = verify_public_plan_airgap({"note": _synth_openrouter_secret()}, [raw_prompt])
    assert not secret_verdict.ok
    assert any(v.code == "SECRET_LEAK" for v in secret_verdict.violations)
    with pytest.raises(AirgapViolationError):
        assert_public_plan_airgap({"note": _synth_openrouter_secret()}, [raw_prompt])

    home_verdict = verify_public_plan_airgap({"note": _synth_posix_home()}, [raw_prompt])
    assert not home_verdict.ok
    assert any(v.code == "LOCAL_HOME_PATH_LEAK" for v in home_verdict.violations)

    ngram_verdict = verify_public_plan_airgap(
        {"summary": "Fix ignoring our strict fail-closed verification gate whenever broken."},
        [raw_prompt],
    )
    assert not ngram_verdict.ok
    assert any(v.code == "RAW_PROMPT_NGRAM_LEAK" for v in ngram_verdict.violations)

    quote_verdict = verify_public_plan_airgap(
        {"summary": f'> {raw_prompt}'},
        [raw_prompt],
    )
    assert not quote_verdict.ok
    assert any(v.code == "VERBATIM_QUOTE_LEAK" for v in quote_verdict.violations)


def test_ensure_airgap_exclude_writes_info_exclude_and_never_gitignore(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    receipt = ensure_airgap_exclude(repo)
    assert receipt.is_git_repo
    assert receipt.exclude_entry_present
    assert receipt.git_check_ignore_passed
    assert not (repo / ".gitignore").exists()

    exclude_file = repo / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    assert AIRGAP_EXCLUDE_ENTRY in exclude_file.read_text(encoding="utf-8")

    check = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", f"{AIRGAP_EXCLUDE_ENTRY}prompts_corpus.jsonl"],
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert check.returncode == 0


def test_ensure_airgap_exclude_fails_closed_on_traversal_and_tracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    with pytest.raises(AirgapViolationError):
        ensure_airgap_exclude(repo, probe_filename="../escape.json")

    tracked_dir = repo / AIRGAP_REL_DIR
    tracked_dir.mkdir(parents=True, exist_ok=True)
    tracked_file = tracked_dir / "leaked.json"
    tracked_file.write_text("{}\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", str(tracked_file.relative_to(repo))],
        check=True,
        capture_output=True,
        **windows_silent_subprocess_kwargs(),
    )

    with pytest.raises(AirgapViolationError):
        ensure_airgap_exclude(repo)


def test_ensure_airgap_exclude_fails_closed_on_symlink_if_supported(tmp_path: Path) -> None:
    repo = tmp_path / "repo_sym"
    _init_git_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    link_path = repo / AIRGAP_REL_DIR
    try:
        os.symlink(outside, link_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation not permitted in this environment")

    with pytest.raises(AirgapViolationError):
        ensure_airgap_exclude(repo)


# ---------------------------------------------------------------------------
# 2. Repo-goal vs live-code drift audit pipeline
# ---------------------------------------------------------------------------


def test_chunk_prompts_lossless_preserves_all_records() -> None:
    prompts = [
        _make_prompt("p1", "alpha " * 30),
        _make_prompt("p2", "beta " * 60),
        _make_prompt("p3", "gamma " * 15, harness="claude"),
    ]
    chunks, receipt = chunk_prompts_lossless(prompts, chunk_target_chars=120)

    assert receipt.total_records == len(prompts)
    assert receipt.records_read == receipt.total_records
    assert receipt.truncated_bytes == 0
    assert receipt.chunks_processed >= 2
    flattened = [p.prompt_id for c in chunks for p in c]
    assert flattened == ["p1", "p2", "p3"]


def test_verify_audit_receipts_valid_and_invalid_cases(tmp_path: Path) -> None:
    target = tmp_path / "src" / "mod.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")

    reqs = [
        RecoveredRequirementV1(
            req_id="ok-req",
            title="Valid receipt",
            summary="Points to lines 1-3.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(EvidenceReceiptV1(file_path="src/mod.py", line_start=1, line_end=3),),
        ),
        RecoveredRequirementV1(
            req_id="missing-receipt",
            title="Missing receipt on realized",
            summary="No receipts.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(),
        ),
        RecoveredRequirementV1(
            req_id="missing-receipt-hollow",
            title="Missing receipt on hollowed",
            summary="No receipts.",
            verdict=VerdictState.HOLLOWED_OUT,
            receipts=(),
        ),
        RecoveredRequirementV1(
            req_id="missing-file",
            title="Missing file",
            summary="Points to nowhere.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(EvidenceReceiptV1(file_path="src/absent.py", line_start=1),),
        ),
        RecoveredRequirementV1(
            req_id="oob-line",
            title="Out of bounds",
            summary="Line 99 does not exist.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(EvidenceReceiptV1(file_path="src/mod.py", line_start=1, line_end=99),),
        ),
        RecoveredRequirementV1(
            req_id="inverted-range",
            title="Inverted line range",
            summary="End before start.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(EvidenceReceiptV1(file_path="src/mod.py", line_start=3, line_end=1),),
        ),
    ]

    result = verify_audit_receipts(tmp_path, reqs)
    assert not result["all_receipts_verified"]
    assert result["verified_requirements"] == 1
    assert "missing-receipt" in result["missing_receipt_req_ids"]
    assert "missing-receipt-hollow" in result["missing_receipt_req_ids"]
    unverified_ids = {item["req_id"] for item in result["unverified_details"]}
    assert "missing-file" in unverified_ids
    assert "oob-line" in unverified_ids
    assert "inverted-range" in unverified_ids


def test_summarize_repo_goal_drift_surfaces_counts_and_lists() -> None:
    reqs = [
        RecoveredRequirementV1(
            req_id="r1",
            title="Realized feature",
            summary="Live.",
            verdict=VerdictState.REALIZED_LIVE,
        ),
        RecoveredRequirementV1(
            req_id="r2",
            title="Dropped feature",
            summary="Missing.",
            verdict=VerdictState.DROPPED,
            priority="P0",
        ),
        RecoveredRequirementV1(
            req_id="r3",
            title="Hollowed feature",
            summary="Stubbed.",
            verdict=VerdictState.HOLLOWED_OUT,
            priority="P1",
        ),
        RecoveredRequirementV1(
            req_id="r4",
            title="Recurring friction",
            summary="Repeatedly corrected.",
            verdict=VerdictState.REPEATED_FRICTION,
            repeat_count=4,
            priority="P0",
        ),
    ]

    summary = summarize_repo_goal_drift(reqs)
    assert summary["has_unfulfilled_goals"]
    assert summary["realized_count"] == 1
    assert summary["dropped_count"] == 1
    assert summary["hollowed_out_count"] == 1
    assert summary["repeated_friction_count"] == 1
    assert summary["actionable_count"] == 3
    assert summary["top_repeated_friction"][0]["req_id"] == "r4"
    unfulfilled_ids = {g["req_id"] for g in summary["unfulfilled_goals"]}
    assert unfulfilled_ids == {"r2", "r3", "r4"}


def test_run_audit_pipeline_with_external_json_scrubs_and_writes_reports(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    src_file = repo / "app.py"
    src_file.write_text("def run():\n    return True\n", encoding="utf-8")

    secret_or = _synth_openrouter_secret()
    posix_home = _synth_posix_home()
    ext_audit = tmp_path / "ext_audit.json"
    ext_audit.write_text(
        json.dumps(
            {
                "requirements": [
                    {
                        "req_id": "req-1",
                        "title": f"Fix token {secret_or}",
                        "summary": f"Loaded from {posix_home}",
                        "verdict": "DROPPED",
                        "repeat_count": 2,
                        "receipts": [],
                        "target_files": ["app.py"],
                        "priority": "P0",
                    }
                ],
                "rejected_paths": [f"Do not store {secret_or} in {posix_home}"],
            }
        ),
        encoding="utf-8",
    )

    payload = run_audit_pipeline(repo, audit_json_path=ext_audit)
    assert payload["ok"]
    assert payload["drift_summary"]["has_unfulfilled_goals"]
    assert payload["drift_summary"]["dropped_count"] == 1

    audit_path = repo / AIRGAP_REL_DIR / AUDIT_REPORT_JSON_FILENAME
    report_path = repo / AIRGAP_REL_DIR / INTENT_GAP_REPORT_FILENAME
    assert audit_path.is_file()
    assert report_path.is_file()

    audit_text = audit_path.read_text(encoding="utf-8")
    assert secret_or not in audit_text
    assert "synthetic_dev" not in audit_text

    exclude_file = repo / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    assert AIRGAP_EXCLUDE_ENTRY in exclude_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. Session trigger deduplication & Bucket-A read-only airlock
# ---------------------------------------------------------------------------


def test_session_trigger_sync_harvest_and_fingerprint_dedup(tmp_path: Path) -> None:
    repo = tmp_path / "demo_repo"
    _init_git_repo(repo)

    codex_dir = tmp_path / "codex_home" / "sessions" / "2026" / "12" / "30"
    codex_dir.mkdir(parents=True, exist_ok=True)
    session_file = codex_dir / "rollout-2026-12-30.jsonl"
    session_file.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "sess-1", "cwd": str(repo)},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Keep our airgap checks fail-closed across every workflow run.",
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    empty_root = tmp_path / "empty_harness"
    empty_root.mkdir(parents=True, exist_ok=True)
    extra_roots = {
        "codex_cli": [tmp_path / "codex_home"],
        "claude_code": [empty_root],
        "antigravity": [empty_root],
    }
    first = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        use_cache=False,
        time_budget_ms=5000.0,
        debounce_seconds=0.0,
        dedup_identical_fingerprint=True,
        extra_roots=extra_roots,
    )
    assert first.ok
    assert first.triggered
    assert first.mode == "sync_harvest"
    assert first.unmined_fingerprint

    lock_path = repo / AUTO_TRIGGER_LOCK_REL_PATH
    assert lock_path.is_file()
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert lock_data["unmined_fingerprint"] == first.unmined_fingerprint
    assert (repo / ".git" / "info" / "exclude").is_file()

    second = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        use_cache=False,
        time_budget_ms=5000.0,
        debounce_seconds=0.0,
        dedup_identical_fingerprint=True,
        extra_roots=extra_roots,
    )
    assert second.ok
    assert not second.triggered
    assert second.reason == "dedup_identical_unmined_set"
    assert second.mode == "deduplicated"


def test_maybe_trigger_recover_intent_on_session_start_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("simulated probe failure")

    monkeypatch.setattr(
        "fractalpus.recover_intent.session_trigger.evaluate_and_trigger_recover_intent",
        _boom,
    )
    receipt = maybe_trigger_recover_intent_on_session_start(tmp_path)
    assert not receipt.ok
    assert not receipt.triggered
    assert receipt.mode == "error"
    assert "fail_open_error" in receipt.reason
