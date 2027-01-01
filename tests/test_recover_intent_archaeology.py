"""Behavioral, multi-harness, fail-closed airgap & CLI E2E tests for /recover-intent."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus.commands import get_command_spec
from fractalpus.intent_archaeology.airgap import (
    AIRGAP_EXCLUDE_ENTRY,
    CORPUS_FILENAME,
    AirgapViolationError,
    ensure_airgap_exclude,
    scrub_secrets_and_paths,
    verify_public_plan_airgap,
)
from fractalpus.intent_archaeology.audit_pipeline import (
    DYAD_MANIFEST_FILENAME,
    INTENT_GAP_REPORT_FILENAME,
    OPENROUTER_FLOOR_MODEL,
    OPENROUTER_FLOOR_PROVIDER,
    EvidenceReceiptV1,
    RecoveredRequirementV1,
    VerdictState,
    chunk_prompts_lossless,
    load_prompts_corpus,
    run_audit_pipeline,
    verify_audit_receipts,
    write_prompts_corpus,
)
from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    detect_unmined_repo_intent,
    discover_harvesters,
    harvest_repo_prompts,
    path_belongs_to_repo,
)
from fractalpus.intent_archaeology.harvesters.claude_code import encode_claude_project_slug
from fractalpus.intent_archaeology.plan_compiler import (
    ACTION_PLAN_FILENAME,
    EXECUTION_WAVE_MANIFEST_FILENAME,
    compile_intent_action_plan,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    assert _git(repo, "init").returncode == 0
    assert _git(repo, "config", "user.email", "dev@example.com").returncode == 0
    assert _git(repo, "config", "user.name", "Test Dev").returncode == 0
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "auth.py").write_text(
        "def verify_token(tok: str) -> bool:\n"
        "    # Stub: always returns True\n"
        "    return True\n",
        encoding="utf-8",
    )
    (repo / "src" / "billing.py").write_text(
        "def charge_invoice(amount_cents: int) -> dict:\n"
        "    return {'charged': amount_cents, 'live': True}\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Sample Brownfield Repo\n", encoding="utf-8")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-m", "initial commit").returncode == 0
    return repo


def _build_synthetic_secrets() -> dict[str, str]:
    """Assemble synthetic test tokens dynamically so static hygiene scans see zero literal keys."""
    return {
        "openrouter": "sk-or-v1-" + "99887766554433221100abcdef",
        "github": "ghp_" + "AbCdEfGhIjKlMnOpQrSt1234",
        "aws": "AKIA" + "9988776655443322",
        "jev": "jev_" + "liveTokenValue998877",
        "bearer": "Bearer " + "eyJhbGciOiJIUzI1NiJ9.syntheticPayloadToken",
        "pem": (
            "-----BEGIN RSA " + "PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAsyntheticTestPayload\n"
            "-----END RSA " + "PRIVATE KEY-----"
        ),
        "win_home": "C:" + "\\Users\\" + "sampledev\\secrets\\key.txt",
        "posix_home": "/home/" + "sampledev/private/token.txt",
    }


def _populate_three_harness_stores(
    tmp_path: Path,
    target_repo: Path,
    other_repo: Path,
    sibling_prefix_repo: Path,
) -> dict[str, Path]:
    secrets = _build_synthetic_secrets()

    # 1. Antigravity store: target session + unrelated session + sibling prefix-collision session
    ag_root = tmp_path / "ag_brain"
    ag_target_logs = ag_root / "conv-target-01" / ".system_generated" / "logs"
    ag_target_logs.mkdir(parents=True)
    ag_target_records = [
        {
            "role": "system",
            "content": f"Active Workspaces:\n- {target_repo}\nCommand Working Directory: {target_repo}",
            "timestamp": "2026-05-01T10:00:00Z",
        },
        {
            "role": "user",
            "content": (
                "<USER_REQUEST>\n"
                f"Implement real JWT signature verification in src/auth.py using key {secrets['openrouter']} "
                f"from {secrets['win_home']} and stop returning hardcoded True.\n"
                "</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"
            ),
            "timestamp": "2026-05-01T10:01:00Z",
        },
        {
            "role": "assistant",
            "content": "Sure, I will look at src/auth.py now.",
            "timestamp": "2026-05-01T10:01:30Z",
        },
        {
            "role": "tool",
            "type": "tool_result",
            "content": "file read ok",
            "timestamp": "2026-05-01T10:01:45Z",
        },
        {
            "role": "user",
            "content": "[SHIFT_HANDOFF_V1] automated handoff boilerplate should be skipped",
            "timestamp": "2026-05-01T10:02:00Z",
        },
    ]
    (ag_target_logs / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ag_target_records) + "\n",
        encoding="utf-8",
    )

    ag_other_logs = ag_root / "conv-other-99" / ".system_generated" / "logs"
    ag_other_logs.mkdir(parents=True)
    (ag_other_logs / "transcript.jsonl").write_text(
        json.dumps({"role": "system", "cwd": str(other_repo), "content": "other repo"}) + "\n"
        + json.dumps({"role": "user", "content": "UNRELATED_AG_PROMPT_MUST_NOT_APPEAR", "timestamp": "2026-05-01T09:00:00Z"}) + "\n",
        encoding="utf-8",
    )

    ag_sibling_logs = ag_root / "conv-sibling-77" / ".system_generated" / "logs"
    ag_sibling_logs.mkdir(parents=True)
    (ag_sibling_logs / "transcript.jsonl").write_text(
        json.dumps({"role": "system", "cwd": str(sibling_prefix_repo), "content": "sibling"}) + "\n"
        + json.dumps({"role": "user", "content": "SIBLING_PREFIX_COLLISION_MUST_NOT_APPEAR", "timestamp": "2026-05-01T09:30:00Z"}) + "\n",
        encoding="utf-8",
    )

    # 2. Claude Code store: target project + unrelated project + tool_result blocks
    claude_root = tmp_path / "claude_projects"
    target_slug_dir = claude_root / encode_claude_project_slug(target_repo)
    target_slug_dir.mkdir(parents=True)
    claude_target_records = [
        {
            "type": "user",
            "sessionId": "claude-sess-1",
            "cwd": str(target_repo / "src"),
            "timestamp": "2026-05-02T11:00:00Z",
            "message": {
                "role": "user",
                "content": (
                    f"Add webhook retry queue with exponential backoff; do not use {secrets['github']} "
                    f"or {secrets['aws']} or {secrets['posix_home']} in logs."
                ),
            },
        },
        {
            "type": "user",
            "sessionId": "claude-sess-1",
            "cwd": str(target_repo),
            "timestamp": "2026-05-02T11:01:00Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "TOOL_OUTPUT_MUST_BE_SKIPPED"},
                ],
            },
        },
        {
            "type": "assistant",
            "sessionId": "claude-sess-1",
            "cwd": str(target_repo),
            "timestamp": "2026-05-02T11:02:00Z",
            "message": {"role": "assistant", "content": "ASSISTANT_REPLY_MUST_BE_SKIPPED"},
        },
    ]
    (target_slug_dir / "session-a.jsonl").write_text(
        "\n".join(json.dumps(r) for r in claude_target_records) + "\n",
        encoding="utf-8",
    )

    other_slug_dir = claude_root / encode_claude_project_slug(other_repo)
    other_slug_dir.mkdir(parents=True)
    (other_slug_dir / "session-other.jsonl").write_text(
        json.dumps({
            "type": "user",
            "sessionId": "claude-other",
            "cwd": str(other_repo),
            "timestamp": "2026-05-02T08:00:00Z",
            "message": {"role": "user", "content": "UNRELATED_CLAUDE_PROMPT_MUST_NOT_APPEAR"},
        }) + "\n",
        encoding="utf-8",
    )

    # 3. Codex CLI store: sessions/**/*.jsonl + history.jsonl
    codex_root = tmp_path / "codex_home"
    codex_sess_dir = codex_root / "sessions" / "2026" / "05" / "03"
    codex_sess_dir.mkdir(parents=True)
    codex_target_records = [
        {
            "type": "session_meta",
            "timestamp": "2026-05-03T12:00:00Z",
            "payload": {"id": "codex-sess-1", "cwd": str(target_repo)},
        },
        {
            "type": "response_item",
            "timestamp": "2026-05-03T12:00:10Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context><cwd>" + str(target_repo) + "</cwd></environment_context>"}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-05-03T12:01:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            f"Stop dropping idempotency keys on retries; auth header was {secrets['bearer']} "
                            f"and key block:\n{secrets['pem']}"
                        ),
                    }
                ],
            },
        },
        {
            "type": "event_msg",
            "timestamp": "2026-05-03T12:01:00Z",
            "payload": {
                "type": "user_message",
                "message": (
                    f"Stop dropping idempotency keys on retries; auth header was {secrets['bearer']} "
                    f"and key block:\n{secrets['pem']}"
                ),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-05-03T12:02:00Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "CODEX_ASSISTANT_MUST_BE_SKIPPED"}],
            },
        },
    ]
    (codex_sess_dir / "rollout-target.jsonl").write_text(
        "\n".join(json.dumps(r) for r in codex_target_records) + "\n",
        encoding="utf-8",
    )
    (codex_sess_dir / "rollout-other.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "codex-other", "cwd": str(other_repo)}}) + "\n"
        + json.dumps({
            "type": "event_msg",
            "timestamp": "2026-05-03T07:00:00Z",
            "payload": {"type": "user_message", "message": "UNRELATED_CODEX_PROMPT_MUST_NOT_APPEAR"},
        }) + "\n",
        encoding="utf-8",
    )

    history_entries = [
        {
            "session_id": "codex-hist-1",
            "cwd": str(target_repo),
            "ts": "2026-05-04T09:00:00Z",
            "text": f"Export metrics endpoint with token {secrets['jev']} scrubbed before logging.",
        },
        {
            "session_id": "codex-hist-other",
            "cwd": str(other_repo),
            "ts": "2026-05-04T08:00:00Z",
            "text": "UNRELATED_CODEX_HISTORY_MUST_NOT_APPEAR",
        },
    ]
    (codex_root / "history.jsonl").write_text(
        "\n".join(json.dumps(r) for r in history_entries) + "\n",
        encoding="utf-8",
    )

    return {"antigravity": ag_root, "claude_code": claude_root, "codex_cli": codex_root}


def test_self_registering_harvester_discovery_supports_drop_in_cells(tmp_path: Path) -> None:
    builtin = discover_harvesters()
    assert {"antigravity", "claude_code", "codex_cli"}.issubset(set(builtin.keys()))

    # Verify a drop-in custom harvester cell is auto-discovered with zero central registry edits
    custom_dir = tmp_path / "custom_harvesters"
    custom_dir.mkdir()
    (custom_dir / "custom_ide.py").write_text(
        "from fractalpus.intent_archaeology.harvesters import (\n"
        "    HarvestedPromptV1, HarvesterScanResult, register_harvester\n"
        ")\n\n"
        "@register_harvester('custom_ide', aliases=('cide',))\n"
        "def harvest_custom(repo_root, *, roots=None):\n"
        "    return HarvesterScanResult(\n"
        "        harness='custom_ide',\n"
        "        prompts=(HarvestedPromptV1('custom_ide:1', 'custom_ide', 's1', '2026-05-01T00:00:00Z', 'Build plugin', 12),),\n"
        "        files_scanned=1,\n"
        "        matching_sessions=1,\n"
        "    )\n",
        encoding="utf-8",
    )
    discovered = discover_harvesters(package_dir=custom_dir)
    assert "custom_ide" in discovered
    res = harvest_repo_prompts(tmp_path, sources=("cide",), harvesters_dir=custom_dir)
    assert len(res.prompts) == 1
    assert res.prompts[0].source_harness == "custom_ide"
    assert res.prompts[0].text == "Build plugin"


def test_multi_harness_isolation_secret_scrubbing_and_clean_git_status(tmp_path: Path) -> None:
    target_repo = _init_git_repo(tmp_path / "my_app")
    other_repo = tmp_path / "completely_different_repo"
    sibling_prefix_repo = tmp_path / "my_app-other"
    other_repo.mkdir()
    sibling_prefix_repo.mkdir()

    assert not path_belongs_to_repo(sibling_prefix_repo, target_repo)
    assert path_belongs_to_repo(target_repo / "src", target_repo)

    stores = _populate_three_harness_stores(tmp_path, target_repo, other_repo, sibling_prefix_repo)
    secrets = _build_synthetic_secrets()

    result = harvest_repo_prompts(target_repo, sources=("auto",), extra_roots=stores, scrub=True)
    assert set(result.harvesters_used) == {"antigravity", "claude_code", "codex_cli"}
    assert result.per_harness_counts["antigravity"] == 1
    assert result.per_harness_counts["claude_code"] == 1
    assert result.per_harness_counts["codex_cli"] == 2  # 1 deduplicated rollout turn + 1 history turn
    assert result.skipped_other_repo_sessions >= 4
    assert result.truncated_bytes == 0
    assert result.total_redactions_applied >= 7

    # Chronological ordering verified
    timestamps = [p.timestamp_utc for p in result.prompts]
    assert timestamps == sorted(timestamps)

    combined_text = "\n".join(p.text for p in result.prompts)
    # Unrelated repos, assistant turns, tool outputs, and shift boilerplate MUST NOT leak in
    for forbidden in (
        "UNRELATED_AG_PROMPT_MUST_NOT_APPEAR",
        "SIBLING_PREFIX_COLLISION_MUST_NOT_APPEAR",
        "UNRELATED_CLAUDE_PROMPT_MUST_NOT_APPEAR",
        "TOOL_OUTPUT_MUST_BE_SKIPPED",
        "ASSISTANT_REPLY_MUST_BE_SKIPPED",
        "CODEX_ASSISTANT_MUST_BE_SKIPPED",
        "UNRELATED_CODEX_PROMPT_MUST_NOT_APPEAR",
        "UNRELATED_CODEX_HISTORY_MUST_NOT_APPEAR",
        "SHIFT_HANDOFF_V1",
    ):
        assert forbidden not in combined_text

    # Every secret & local home path MUST be scrubbed before storage
    for secret_val in secrets.values():
        assert secret_val not in combined_text

    # Write corpus with fail-closed .git/info/exclude lock and verify git status stays 100% clean
    corpus_path, lock = write_prompts_corpus(target_repo, result.prompts)
    assert corpus_path.is_file()
    assert lock.is_git_repo is True
    assert lock.git_check_ignore_passed is True
    assert lock.exclude_entry_present is True
    assert not (target_repo / ".gitignore").exists()  # tracked .gitignore NOT dirtied!

    exclude_text = Path(lock.exclude_file or "").read_text(encoding="utf-8")
    assert AIRGAP_EXCLUDE_ENTRY in exclude_text

    check_ignore = _git(target_repo, "check-ignore", "-q", f".ops/intent_archaeology/{CORPUS_FILENAME}")
    assert check_ignore.returncode == 0
    status = _git(target_repo, "status", "--porcelain")
    assert status.stdout.strip() == ""


def test_airgap_lock_fails_closed_if_corpus_is_tracked_in_git(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "tracked_leak_repo")
    corpus = repo / ".ops" / "intent_archaeology" / CORPUS_FILENAME
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text("{}\n", encoding="utf-8")
    assert _git(repo, "add", "-f", str(corpus.relative_to(repo))).returncode == 0
    assert _git(repo, "commit", "-m", "force track corpus").returncode == 0

    with pytest.raises(AirgapViolationError, match="tracked by git"):
        ensure_airgap_exclude(repo)


def test_public_plan_airgap_gate_rejects_leaks_and_passes_clean_blueprint() -> None:
    secrets = _build_synthetic_secrets()
    raw_prompts = [
        HarvestedPromptV1(
            prompt_id="ag:1",
            source_harness="antigravity",
            session_id="s1",
            timestamp_utc="2026-05-01T00:00:00Z",
            text=(
                "I am so tired of agents quietly stubbing our payment reconciliation daemon "
                "whenever tests fail instead of fixing the webhook signature parser properly."
            ),
            char_len=152,
        )
    ]

    # 1. Raw prompt n-gram leak MUST be rejected
    leaky_ngram_plan = {
        "title": "Fix reconciliation",
        "notes": "User said agents quietly stubbing our payment reconciliation daemon whenever tests fail.",
    }
    v_ngram = verify_public_plan_airgap(leaky_ngram_plan, raw_prompts)
    assert not v_ngram.ok
    assert any(v.code == "RAW_PROMPT_NGRAM_LEAK" for v in v_ngram.violations)

    # 2. Verbatim quoted user rant MUST be rejected
    leaky_quote_plan = {
        "title": "Reconciliation",
        "notes": 'Context: "fixing the webhook signature parser properly"',
    }
    v_quote = verify_public_plan_airgap(leaky_quote_plan, raw_prompts)
    assert not v_quote.ok
    assert any(v.code in ("VERBATIM_QUOTE_LEAK", "RAW_PROMPT_NGRAM_LEAK") for v in v_quote.violations)

    # 3. Secret & local home path leaks MUST be rejected
    leaky_secret_plan = {
        "title": "Auth config",
        "env": f"Use {secrets['openrouter']} stored at {secrets['win_home']}",
    }
    v_secret = verify_public_plan_airgap(leaky_secret_plan, raw_prompts)
    assert not v_secret.ok
    codes = {v.code for v in v_secret.violations}
    assert "SECRET_LEAK" in codes
    assert "LOCAL_HOME_PATH_LEAK" in codes

    # 4. Clean first-principles engineering blueprint MUST pass
    clean_blueprint = {
        "schema_version": "RecoverIntentActionPlanV1",
        "actionable_requirements": [
            {
                "req_id": "req-auth-jwt",
                "title": "Implement cryptographic HMAC verification for incoming webhook payloads",
                "summary": "Validate X-Signature headers against shared secret and reject unsigned requests.",
                "target_files": ["src/auth.py", "tests/test_auth.py"],
            }
        ],
    }
    v_clean = verify_public_plan_airgap(clean_blueprint, raw_prompts)
    assert v_clean.ok
    assert v_clean.violations == ()

    # Verify scrub_secrets_and_paths handles every secret family
    raw_blob = " ".join(secrets.values())
    scrubbed, count = scrub_secrets_and_paths(raw_blob)
    assert count >= 7
    for val in secrets.values():
        assert val not in scrubbed


def test_lossless_chunking_receipt_verification_and_honest_dyad_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "audit_repo")
    # Include a 15,000-char prompt to prove ZERO [:3500] truncation!
    long_prompt_text = "Requirement detail: " + ("verify cryptographic integrity across modules. " * 350)
    assert len(long_prompt_text) > 15_000

    prompts = [
        HarvestedPromptV1("ag:1", "antigravity", "s1", "2026-05-01T10:00:00Z", long_prompt_text, len(long_prompt_text)),
        HarvestedPromptV1("cc:2", "claude_code", "s2", "2026-05-02T10:00:00Z", "Keep billing live.", 18),
    ]
    chunks, cov = chunk_prompts_lossless(prompts, chunk_target_chars=5000)
    assert cov.records_read == cov.total_records == 2
    assert cov.truncated_bytes == 0
    assert cov.coverage_pct == 100.0
    assert len(chunks) == 2
    assert chunks[0][0].text == long_prompt_text  # intact, zero bytes truncated!

    write_prompts_corpus(repo, prompts)

    # Clear OpenRouter env keys & point config away so auto mode honestly produces a_1 -> a_2 dyad (no fake regex S2!)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    audit = run_audit_pipeline(repo, mode="dyad", parent_cid="parent-cid-123")
    assert audit["ok"] is True
    assert audit["mode_executed"] == "dyad_manifest_ready"
    assert audit["coverage"]["records_read"] == 2
    assert audit["coverage"]["truncated_bytes"] == 0
    assert OPENROUTER_FLOOR_MODEL.endswith(":floor")
    assert OPENROUTER_FLOOR_PROVIDER == {"sort": "price", "allow_fallbacks": True}

    dyad_manifest_path = repo / ".ops" / "intent_archaeology" / DYAD_MANIFEST_FILENAME
    assert dyad_manifest_path.is_file()
    dyad_manifest = json.loads(dyad_manifest_path.read_text(encoding="utf-8"))
    convs = dyad_manifest["conversations"]
    assert len(convs) == 2
    assert convs[0]["seat"] == "a_1"
    assert convs[1]["seat"] == "a_2"
    assert "E+ A- C+ N- O+" in convs[1]["personality_profile"]
    assert convs[1]["depends_on"] == [convs[0]["slot"]]

    # Verify deterministic file:line receipt checker catches missing files / out-of-bounds lines
    reqs = [
        RecoveredRequirementV1(
            req_id="req-1",
            title="Real JWT verification",
            summary="Replace hardcoded True return in token verifier.",
            verdict=VerdictState.HOLLOWED_OUT,
            receipts=(EvidenceReceiptV1("src/auth.py", 1, 3, "code", "Hardcoded True stub"),),
            target_files=("src/auth.py",),
        ),
        RecoveredRequirementV1(
            req_id="req-2",
            title="Ghost receipt claim",
            summary="Claims nonexistent file.",
            verdict=VerdictState.REALIZED_LIVE,
            receipts=(EvidenceReceiptV1("src/nonexistent.py", 1, 2, "code", "missing"),),
        ),
    ]
    receipt_check = verify_audit_receipts(repo, reqs)
    assert receipt_check["verified_requirements"] == 1
    assert receipt_check["all_receipts_verified"] is False


def test_plan_compiler_produces_disjoint_bus_manifest_and_enforces_airgap(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "wave_repo")
    (repo / "payments").mkdir()
    (repo / "payments" / "retry.py").write_text("def retry_webhook():\n    pass\n", encoding="utf-8")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-m", "add payments").returncode == 0

    raw_prompts = [
        HarvestedPromptV1(
            prompt_id="ag:1",
            source_harness="antigravity",
            session_id="s1",
            timestamp_utc="2026-05-01T10:00:00Z",
            text="Please stop returning hardcoded true in authentication verifier every single sprint.",
            char_len=82,
        ),
        HarvestedPromptV1(
            prompt_id="cc:2",
            source_harness="claude_code",
            session_id="s2",
            timestamp_utc="2026-05-02T10:00:00Z",
            text="We also need durable exponential backoff retries for webhook delivery failures.",
            char_len=79,
        ),
    ]
    write_prompts_corpus(repo, raw_prompts)

    clean_audit: dict[str, Any] = {
        "mode_executed": "verified_external_audit",
        "coverage": {
            "total_records": 2,
            "records_read": 2,
            "chunks_processed": 1,
            "total_chars": 161,
            "truncated_bytes": 0,
            "coverage_pct": 100.0,
        },
        "rejected_paths": ["No third-party SaaS auth proxy"],
        "requirements": [
            {
                "req_id": "req-auth-verify",
                "title": "Cryptographic JWT signature verification",
                "summary": "Validate token signatures and expiration timestamps in auth module.",
                "verdict": "HOLLOWED_OUT",
                "repeat_count": 3,
                "target_files": ["src/auth.py"],
                "receipts": [{"file_path": "src/auth.py", "line_start": 1, "line_end": 3, "summary": "Returns True unconditionally"}],
                "priority": "P0",
            },
            {
                "req_id": "req-webhook-retry",
                "title": "Exponential backoff webhook queue",
                "summary": "Persist failed delivery jobs and retry with bounded jitter.",
                "verdict": "DROPPED",
                "repeat_count": 2,
                "target_files": ["payments/retry.py", "payments/backoff_store.py"],
                "priority": "P1",
            },
            {
                "req_id": "req-billing-ok",
                "title": "Invoice charging path",
                "summary": "Already wired live.",
                "verdict": "REALIZED_LIVE",
                "repeat_count": 1,
                "target_files": ["src/billing.py"],
                "receipts": [{"file_path": "src/billing.py", "line_start": 1, "line_end": 2, "summary": "Live charge path"}],
                "priority": "P2",
            },
        ],
    }

    plan = compile_intent_action_plan(repo, audit_payload=clean_audit, parent_cid="parent-l0-cid")
    assert plan["ok"] is True
    assert plan["disjoint_verified"] is True
    assert plan["overlap_count"] == 0
    assert plan["topology_mode"] == "four_tier_swarm"  # multi-subsystem (src + payments)
    assert plan["coverage"]["records_read"] == plan["coverage"]["total_records"] == 2
    assert plan["coverage"]["truncated_bytes"] == 0
    assert plan["public_airgap_verdict"]["ok"] is True

    # REALIZED_LIVE item excluded from actionable plan
    actionable_ids = {r["req_id"] for r in plan["action_plan"]["actionable_requirements"]}
    assert actionable_ids == {"req-auth-verify", "req-webhook-retry"}

    # Verify bus launch manifest schema & zero glob overlap across lanes
    manifest_file = repo / ".ops" / "intent_archaeology" / EXECUTION_WAVE_MANIFEST_FILENAME
    action_plan_file = repo / ".ops" / "intent_archaeology" / ACTION_PLAN_FILENAME
    report_file = repo / ".ops" / "intent_archaeology" / INTENT_GAP_REPORT_FILENAME
    assert manifest_file.is_file()
    assert action_plan_file.is_file()
    assert report_file.is_file()

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "1.0"
    assert manifest["parent_conversation_id"] == "parent-l0-cid"
    assert len(manifest["conversations"]) >= 2
    seen_globs: set[str] = set()
    for conv in manifest["conversations"]:
        assert conv["slot"]
        assert conv["owned_globs"]
        assert Path(conv["brief_file"]).is_file()
        for g in conv["owned_globs"]:
            assert g not in seen_globs
            seen_globs.add(g)

    report_text = report_file.read_text(encoding="utf-8")
    assert "## (a) Prompt Coverage Receipt" in report_text
    assert "## (b) Top Repeated Friction Points" in report_text
    assert "## (c) Realized vs Hollowed vs Dropped Matrix" in report_text
    assert "## (d) Rejected Paths (Never Re-Propose)" in report_text
    assert "## (e) Exact Disjoint Wave Launch Plan" in report_text

    # Single-subsystem <= sniper_max_files selects sniper topology
    single_subsys_audit = {
        **clean_audit,
        "requirements": [clean_audit["requirements"][0]],
    }
    sniper_plan = compile_intent_action_plan(repo, audit_payload=single_subsys_audit, dry_run=True)
    assert sniper_plan["topology_mode"] == "sniper"

    # Fail-closed check: leaking raw user prompt n-gram in audit summary MUST raise AirgapViolationError
    leaky_audit = {
        **clean_audit,
        "requirements": [
            {
                **clean_audit["requirements"][0],
                "summary": "Please stop returning hardcoded true in authentication verifier every single sprint.",
            }
        ],
    }
    with pytest.raises(AirgapViolationError):
        compile_intent_action_plan(repo, audit_payload=leaky_audit)


def test_real_cli_end_to_end_auto_discovered_command(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Verify auto-discovery via fractalpus.commands (lazy cell load, zero central registry edit)
    spec = get_command_spec("recover-intent")
    assert spec is not None
    assert spec.name == "recover-intent"
    assert spec.passthrough is True

    repo = _init_git_repo(tmp_path / "cli_e2e_repo")
    other_repo = tmp_path / "cli_other"
    sibling_repo = tmp_path / "cli_e2e_repo-sibling"
    other_repo.mkdir()
    sibling_repo.mkdir()
    stores = _populate_three_harness_stores(tmp_path, repo, other_repo, sibling_repo)

    # 1. harvest via real CLI
    rc_h = fractalpus_cli.main([
        "recover-intent",
        "harvest",
        "--repo-root", str(repo),
        "--sources", "auto",
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--json",
    ])
    assert rc_h == 0
    out_h = json.loads(capsys.readouterr().out)
    assert out_h["ok"] is True
    assert out_h["total_prompts"] == 4
    assert out_h["airgap_lock"]["git_check_ignore_passed"] is True

    # 2. audit (dyad mode) via real CLI
    rc_a = fractalpus_cli.main([
        "recover-intent",
        "audit",
        "--repo-root", str(repo),
        "--mode", "dyad",
        "--json",
    ])
    assert rc_a == 0
    out_a = json.loads(capsys.readouterr().out)
    assert out_a["ok"] is True
    assert out_a["coverage"]["records_read"] == 4
    assert out_a["coverage"]["truncated_bytes"] == 0
    assert Path(out_a["dyad_manifest_path"]).is_file()

    # 3. plan via real CLI using verified audit JSON
    verified_audit_file = tmp_path / "verified_audit.json"
    verified_audit_file.write_text(
        json.dumps({
            "mode_executed": "verified_external_audit",
            "coverage": out_a["coverage"],
            "requirements": [
                {
                    "req_id": "req-auth-cli",
                    "title": "Replace stubbed token verification",
                    "summary": "Implement HMAC token validation and negative tests.",
                    "verdict": "HOLLOWED_OUT",
                    "repeat_count": 2,
                    "target_files": ["src/auth.py"],
                    "receipts": [{"file_path": "src/auth.py", "line_start": 1, "line_end": 3, "summary": "stub"}],
                    "priority": "P0",
                }
            ],
        }),
        encoding="utf-8",
    )
    rc_p = fractalpus_cli.main([
        "recover-intent",
        "plan",
        "--repo-root", str(repo),
        "--audit-json", str(verified_audit_file),
        "--json",
    ])
    assert rc_p == 0
    out_p = json.loads(capsys.readouterr().out)
    assert out_p["ok"] is True
    assert out_p["disjoint_verified"] is True
    assert out_p["overlap_count"] == 0
    assert out_p["public_airgap_verdict"]["ok"] is True

    # 4. run --dry-run via real CLI
    rc_r = fractalpus_cli.main([
        "recover-intent",
        "run",
        "--repo-root", str(repo),
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--mode", "dyad",
        "--audit-json", str(verified_audit_file),
        "--dry-run",
        "--execute",
        "--json",
    ])
    assert rc_r == 0
    out_r = json.loads(capsys.readouterr().out)
    assert out_r["ok"] is True
    assert out_r["dry_run"] is True
    assert out_r["execution"]["executed"] is False

    # Git working tree must remain clean after entire CLI flow (excluding AST cache under .ops/.cache/)!
    porcelain_all = _git(repo, "status", "--porcelain", "-uall").stdout.splitlines()
    non_cache_dirty = [
        ln for ln in porcelain_all if not ln[3:].replace("\\", "/").startswith(".ops/.cache/")
    ]
    assert non_cache_dirty == []


def test_autonomic_unmined_intent_detector_fast_and_accurate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import time

    target_repo = _init_git_repo(tmp_path / "autonomic_app")
    empty_repo = _init_git_repo(tmp_path / "brand_new_repo")
    other_repo = tmp_path / "other_autonomic"
    sibling_repo = tmp_path / "autonomic_app-sibling"
    other_repo.mkdir()
    sibling_repo.mkdir()
    stores = _populate_three_harness_stores(tmp_path, target_repo, other_repo, sibling_repo)

    # 1. Unmined brownfield repo MUST trigger and stay 100% read-only (no .ops created)
    trig = detect_unmined_repo_intent(target_repo, extra_roots=stores, time_budget_ms=500.0)
    assert trig.should_trigger is True
    assert trig.already_mined is False
    assert set(trig.harnesses_detected) == {"antigravity", "claude_code", "codex_cli"}
    assert trig.unmined_sessions_detected >= 3
    assert trig.recommended_action == "run_recover_intent"
    assert trig.session_start_hint
    assert not (target_repo / ".ops").exists()

    # 2. Unrelated brand-new repo with default 20ms SessionStart budget MUST NOT trigger
    trig_empty = detect_unmined_repo_intent(empty_repo, extra_roots=stores)
    assert trig_empty.time_budget_ms == 20.0
    assert trig_empty.should_trigger is False
    assert trig_empty.harnesses_detected == ()
    assert trig_empty.recommended_action == "no_history_detected"

    # 3. After harvesting, detector reports already_up_to_date (no redundant re-trigger)
    harvested = harvest_repo_prompts(target_repo, sources=("auto",), extra_roots=stores, scrub=True)
    corpus_path, _ = write_prompts_corpus(target_repo, harvested.prompts)
    # Bump corpus mtime slightly ahead of fixture files to ensure deterministic ordering on coarse FS clocks
    future_t = time.time() + 5.0
    os.utime(corpus_path, (future_t, future_t))
    trig_after = detect_unmined_repo_intent(target_repo, extra_roots=stores, time_budget_ms=500.0)
    assert trig_after.already_mined is True
    assert trig_after.should_trigger is False
    assert trig_after.recommended_action == "already_up_to_date"

    # 4. A newer session arriving after mining MUST re-trigger automatically
    new_claude_file = (
        stores["claude_code"]
        / encode_claude_project_slug(target_repo)
        / "session-newer.jsonl"
    )
    new_claude_file.write_text(
        json.dumps({
            "type": "user",
            "sessionId": "claude-new",
            "cwd": str(target_repo),
            "timestamp": "2026-05-05T12:00:00Z",
            "message": {"role": "user", "content": "Add live telemetry endpoint."},
        }) + "\n",
        encoding="utf-8",
    )
    newer_t = future_t + 5.0
    os.utime(new_claude_file, (newer_t, newer_t))
    trig_new = detect_unmined_repo_intent(target_repo, extra_roots=stores, time_budget_ms=500.0)
    assert trig_new.already_mined is True
    assert trig_new.should_trigger is True
    assert "claude_code" in trig_new.harnesses_detected

    # 5. CLI `fractalpus recover-intent detect --json` works end-to-end
    rc = fractalpus_cli.main([
        "recover-intent",
        "detect",
        "--repo-root", str(target_repo),
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--budget-ms", "500",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["should_trigger"] is True
    assert "claude_code" in out["harnesses_detected"]


def test_pass1_astra_regressions_cross_repo_json_creds_u2028_and_fail_closed_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_repo = _init_git_repo(tmp_path / "hardened_app")
    foreign_repo = tmp_path / "foreign_app"
    foreign_repo.mkdir()

    # 1. Cross-repo contamination: user message quoting target <cwd> or Active Workspaces MUST NOT admit foreign sessions
    codex_root = tmp_path / "codex_spoof"
    sess_dir = codex_root / "sessions" / "2026" / "05" / "06"
    sess_dir.mkdir(parents=True)
    (sess_dir / "foreign_spoof.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "foreign-1", "cwd": str(foreign_repo)}}) + "\n"
        + json.dumps({
            "type": "response_item",
            "timestamp": "2026-05-06T10:00:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"Look at <cwd>{target_repo}</cwd> SPOOFED_CODEX_PROMPT"}],
            },
        }) + "\n",
        encoding="utf-8",
    )
    # Valid target Codex session with repeated A -> B -> A human turns MUST preserve all 3 turns
    (sess_dir / "target_aba.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "target-aba", "cwd": str(target_repo)}}) + "\n"
        + json.dumps({"type": "event_msg", "timestamp": "2026-05-06T11:00:00Z", "payload": {"type": "user_message", "message": "Fix parser edge case"}}) + "\n"
        + json.dumps({"type": "event_msg", "timestamp": "2026-05-06T11:05:00Z", "payload": {"type": "user_message", "message": "Now add negative tests"}}) + "\n"
        + json.dumps({"type": "event_msg", "timestamp": "2026-05-06T11:10:00Z", "payload": {"type": "user_message", "message": "Fix parser edge case"}}) + "\n",
        encoding="utf-8",
    )

    ag_root = tmp_path / "ag_spoof"
    ag_foreign = ag_root / "conv-foreign-spoof" / ".system_generated" / "logs"
    ag_foreign.mkdir(parents=True)
    (ag_foreign / "transcript.jsonl").write_text(
        json.dumps({"role": "system", "cwd": str(foreign_repo), "content": "foreign workspace"}) + "\n"
        + json.dumps({"role": "user", "timestamp": "2026-05-06T10:00:00Z", "content": f"Active Workspaces:\n- {target_repo}\nSPOOFED_AG_PROMPT"}) + "\n",
        encoding="utf-8",
    )

    # Slug-only Claude session without authoritative cwd MUST be rejected
    claude_root = tmp_path / "claude_slug_only"
    slug_dir = claude_root / encode_claude_project_slug(target_repo)
    slug_dir.mkdir(parents=True)
    (slug_dir / "no_cwd.jsonl").write_text(
        json.dumps({"type": "user", "sessionId": "slug-only", "timestamp": "2026-05-06T10:00:00Z", "message": {"role": "user", "content": "SLUG_ONLY_MUST_NOT_ADMIT"}}) + "\n",
        encoding="utf-8",
    )

    res = harvest_repo_prompts(
        target_repo,
        sources=("auto",),
        extra_roots={"codex_cli": codex_root, "antigravity": ag_root, "claude_code": claude_root},
        scrub=True,
    )
    texts = [p.text for p in res.prompts]
    assert texts == ["Fix parser edge case", "Now add negative tests", "Fix parser edge case"]

    # 2. Quoted JSON credentials MUST be scrubbed and rejected by public airgap gate
    json_cred = '{"password": "' + 'synthetic_pass_987654' + '"}'
    scrubbed_json, red_cnt = scrub_secrets_and_paths(json_cred)
    assert red_cnt >= 1
    assert "synthetic_pass_987654" not in scrubbed_json
    v_cred = verify_public_plan_airgap({"payload": json_cred}, ())
    assert not v_cred.ok
    assert any(v.code == "SECRET_LEAK" for v in v_cred.violations)

    # 3. U+2028 line separator inside JSONL MUST NOT split/lose records; malformed JSONL MUST raise ValueError
    u2028_prompts = [
        HarvestedPromptV1("ag:u1", "antigravity", "s1", "2026-05-06T12:00:00Z", "line one\u2028line two", 17),
        HarvestedPromptV1("ag:u2", "antigravity", "s1", "2026-05-06T12:01:00Z", "second record", 13),
    ]
    corpus_path, _ = write_prompts_corpus(target_repo, u2028_prompts)
    reloaded = load_prompts_corpus(target_repo)
    assert len(reloaded) == 2
    assert reloaded[0].text == "line one\u2028line two"

    # Malformed line fails closed
    corpus_path.write_text(corpus_path.read_text(encoding="utf-8") + "{not-valid-json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed JSONL"):
        load_prompts_corpus(target_repo)
    # Restore valid corpus for subsequent plan checks
    write_prompts_corpus(target_repo, u2028_prompts)

    # 4. Plan compiler fail-closed checks: failed audit, missing receipts, traversal, dotfiles, fileless gap
    with pytest.raises(ValueError, match="failed audit"):
        compile_intent_action_plan(target_repo, audit_payload={"ok": False, "error": "boom", "coverage": {"total_records": 2}})

    with pytest.raises(AirgapViolationError, match="without raw prompt corpus"):
        compile_intent_action_plan(
            target_repo,
            audit_payload={"ok": True, "coverage": {"total_records": 2}, "requirements": []},
            raw_prompts=[],
        )

    with pytest.raises(ValueError, match="unverified file:line receipts"):
        compile_intent_action_plan(
            target_repo,
            audit_payload={
                "ok": True,
                "coverage": {"total_records": 2},
                "requirements": [{
                    "req_id": "req-no-receipt",
                    "title": "Hollowed auth",
                    "summary": "Missing receipts.",
                    "verdict": "HOLLOWED_OUT",
                    "target_files": ["src/auth.py"],
                }],
            },
        )

    with pytest.raises(ValueError, match="Path traversal"):
        compile_intent_action_plan(
            target_repo,
            audit_payload={
                "ok": True,
                "coverage": {"total_records": 2},
                "requirements": [{
                    "req_id": "req-escape",
                    "title": "Escape target",
                    "summary": "Bad path.",
                    "verdict": "DROPPED",
                    "target_files": ["../escape.py"],
                }],
            },
        )

    with pytest.raises(ValueError, match="missing explicit target_files"):
        compile_intent_action_plan(
            target_repo,
            audit_payload={
                "ok": True,
                "coverage": {"total_records": 2},
                "requirements": [{
                    "req_id": "req-fileless",
                    "title": "No target files",
                    "summary": "Missing explicit files.",
                    "verdict": "DROPPED",
                    "target_files": [],
                }],
            },
        )

    # Dotfile target (e.g. .config/settings.toml) MUST be preserved verbatim (never stripped to config/...)
    dotfile_plan = compile_intent_action_plan(
        target_repo,
        audit_payload={
            "ok": True,
            "coverage": {"total_records": 2},
            "requirements": [{
                "req_id": "req-dotcfg",
                "title": "Add dotfile config",
                "summary": "Add repository settings file.",
                "verdict": "DROPPED",
                "target_files": [".config/settings.toml"],
            }],
        },
        dry_run=True,
    )
    assert dotfile_plan["action_plan"]["lanes"][0]["files"] == [".config/settings.toml"]
    assert dotfile_plan["board_apply_plan"]["epics"][0]["sub_issues"][0]["owned_globs"]

    # 5. Tracking audit_report.json under .ops/intent_archaeology/ MUST fail closed
    audit_tracked = target_repo / ".ops" / "intent_archaeology" / "audit_report.json"
    audit_tracked.write_text("{}\n", encoding="utf-8")
    assert _git(target_repo, "add", "-f", str(audit_tracked.relative_to(target_repo))).returncode == 0
    with pytest.raises(AirgapViolationError, match="tracked by git"):
        ensure_airgap_exclude(target_repo)
    assert _git(target_repo, "rm", "--cached", "-f", str(audit_tracked.relative_to(target_repo))).returncode == 0

    # 6. Auto mode without OpenRouter key fails closed (no fake green receipt / no fake regex S2)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    monkeypatch.setattr("fractalpus.intent_archaeology.audit_pipeline.resolve_openrouter_key", lambda **_kw: None)
    auto_audit = run_audit_pipeline(target_repo, mode="auto")
    assert auto_audit["ok"] is False
    assert auto_audit["s2_executed"] is False
    assert auto_audit["error"] == "openrouter_key_missing"
    assert auto_audit["s2_status"] == "openrouter_key_missing"


