"""Behavioral tests for Wave-4B (#4085 / #4161) <5ms Composition Reflex Hook."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

from hooks.composition_reflex_hook import (
    CompositionReflexController,
    ExtractedPortalDraftV1,
    PortalIndex,
    clear_portal_index_cache,
    get_portal_index,
    handle_event,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT = REPO_ROOT / "hooks" / "composition_reflex_hook.py"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_matches_real_repo_portals_with_actionable_nudge() -> None:
    clear_portal_index_cache()
    idx = get_portal_index(REPO_ROOT)
    assert idx.portal_count >= 10

    py_match = idx.match("ruff check . && pytest -q")
    assert py_match is not None
    assert py_match.portal_id in {"pre-pr-verify", "stack-python-verify"}
    assert f"fractalpus do {py_match.portal_id}" in py_match.nudge
    assert py_match.confidence >= 0.45
    assert py_match.elapsed_ms < 5.0

    prune_match = idx.match("git worktree prune && fractalpus bus retire --archive")
    assert prune_match is not None
    assert prune_match.portal_id == "retire-and-prune"
    assert "fractalpus do retire-and-prune" in prune_match.nudge

    board_match = idx.match("fractalpus board batch link issues")
    assert board_match is not None
    assert board_match.portal_id == "board-batch"
    assert "fractalpus do board-batch" in board_match.nudge

    # Already using a portal should never nag.
    assert idx.match("fractalpus do pre-pr-verify") is None


def test_matches_temp_ops_smartscripts_and_refreshes_on_mtime_change(tmp_path: Path) -> None:
    clear_portal_index_cache()
    ops_dir = tmp_path / ".ops" / "smartscripts"
    ops_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        ops_dir / "deploy-preview.smartscript.json",
        {
            "skill_id": "deploy-preview",
            "workflow_name": "Deploy Preview Bundle",
            "description": "Build and publish preview bundle via wrangler deploy",
            "keywords": ["wrangler", "deploy", "preview"],
            "steps": [{"step_index": 0, "action": "wrangler deploy --env preview"}],
        },
    )

    idx = PortalIndex(tmp_path)
    match = idx.match("wrangler deploy --env preview")
    assert match is not None
    assert match.portal_id == "deploy-preview"
    assert match.source == "ops_smartscripts"
    assert "fractalpus do deploy-preview" in match.nudge

    # Add a second portal and verify mtime-validated refresh picks it up.
    time.sleep(0.02)
    _write_json(
        ops_dir / "db-migrate.smartscript.json",
        {
            "id": "db-migrate",
            "name": "Database Migrate",
            "description": "Run alembic upgrade head migrations safely",
            "keywords": ["alembic", "upgrade", "migrate"],
        },
    )
    match2 = idx.match("alembic upgrade head", check_mtime=True)
    assert match2 is not None
    assert match2.portal_id == "db-migrate"


def test_warm_reflex_match_latency_is_strictly_under_5ms() -> None:
    clear_portal_index_cache()
    idx = get_portal_index(REPO_ROOT)
    # Warmup call
    assert idx.match("ruff check .") is not None

    samples_ms: list[float] = []
    for _ in range(30):
        t0 = time.perf_counter_ns()
        res = idx.match("ruff check .", check_mtime=False)
        samples_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        assert res is not None

    samples_ms.sort()
    p95_ms = samples_ms[int(0.95 * (len(samples_ms) - 1))]
    assert p95_ms < 5.0, f"Expected warm p95 < 5.0ms, got {p95_ms:.4f}ms"


def test_pause_extract_verify_resume_lifecycle_with_secret_redaction_and_cooldown(
    tmp_path: Path,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    controller = CompositionReflexController(tmp_path, recurrence_threshold=3, persist=True)

    # Recurring uncompiled command with a synthetic bearer token and local user path.
    synthetic_user_path = "C:\\" + "Users" + "\\alice\\out.json"
    secret_cmd = (
        "curl -H 'Authorization: Bearer supersecretvalue12345' "
        f"https://example.invalid/api/v1/items --output {synthetic_user_path}"
    )

    r1 = controller.observe(secret_cmd)
    assert r1.state == "IDLE"
    assert r1.occurrence_count == 1
    assert r1.draft is None

    r2 = controller.observe(secret_cmd)
    assert r2.state == "IDLE"
    assert r2.occurrence_count == 2
    assert r2.draft is None

    r3 = controller.observe(secret_cmd)
    assert r3.state == "RESUME"
    assert r3.transitions == ("PAUSE", "EXTRACT", "VERIFY", "RESUME")
    assert r3.occurrence_count == 3
    assert r3.draft is not None
    assert r3.draft.schema_version == "smartscript.v2"
    assert r3.verification is not None
    assert r3.verification.passed is True
    assert "supersecretvalue12345" not in json.dumps(r3.draft.to_dict())
    assert "alice" not in json.dumps(r3.draft.to_dict())
    assert "PAUSE->EXTRACT->VERIFY->RESUME" in r3.advisory

    # State persisted atomically under .ops/reflex/composition_reflex_state.json
    assert controller.state_path is not None
    assert controller.state_path.is_file()

    # Cooldown/reset on RESUME: 4th occurrence must NOT immediately nag again.
    r4 = controller.observe(secret_cmd)
    assert r4.state == "IDLE"
    assert r4.occurrence_count == 1
    assert r4.advisory == ""


def test_verify_draft_rejects_secret_leak_and_invented_caps(tmp_path: Path) -> None:
    controller = CompositionReflexController(tmp_path, persist=False)
    synthetic_tok = "ghp_" + ("a1b2c3d4" * 3)
    bad_draft = ExtractedPortalDraftV1(
        schema_version="smartscript.v2",
        portal_id="bad-draft",
        workflow_name="Bad Draft",
        description="Contains leaked token and invented cap",
        source_fingerprint="deadbeef12345678",
        recurrence_count=3,
        parameters=[],
        steps=[
            {
                "step_index": 0,
                "action": f"export HARD_CAP_WORKERS=4 && echo {synthetic_tok}",
            }
        ],
    )
    verdict = controller.verify_draft(bad_draft)
    assert verdict.passed is False
    assert verdict.checks["no_secret_leak"] is False
    assert verdict.checks["no_invented_caps"] is False


def test_subprocess_isolated_cli_bench_and_stdin_hook_modes() -> None:
    # 1. Direct CLI benchmark mode under `python -I -S -B`
    cli_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(HOOK_SCRIPT),
            "--command",
            "ruff check .",
            "--repo-root",
            str(REPO_ROOT),
            "--bench",
            "25",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr
    receipt = json.loads(cli_proc.stdout)
    assert receipt["matched"] is True
    assert receipt["under_5ms_budget"] is True
    assert receipt["p95_ms"] < 5.0
    assert receipt["match"]["portal_id"] in {"pre-pr-verify", "stack-python-verify"}

    # 2. Stdin PreToolUse JSON mode under `python -I -S -B`
    hook_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "ruff check ."},
        "cwd": str(REPO_ROOT),
    }
    stdin_proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(HOOK_SCRIPT)],
        input=json.dumps(hook_payload),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert stdin_proc.returncode == 0, stdin_proc.stderr
    hook_out = json.loads(stdin_proc.stdout)
    serialized = json.dumps(hook_out)
    assert "fractalpus do " in serialized

    # 3. Fail-open on malformed stdin under `python -I -S -B`
    bad_proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(HOOK_SCRIPT)],
        input="{not valid json!!!",
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert bad_proc.returncode == 0, bad_proc.stderr
    bad_out = json.loads(bad_proc.stdout)
    assert isinstance(bad_out, dict)


def test_handle_event_ignores_non_command_tools() -> None:
    resp = handle_event(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "read_file",
            "tool_input": {"Path": "README.md"},
            "cwd": str(REPO_ROOT),
        }
    )
    assert isinstance(resp, dict)
    assert "COMPOSITION-REFLEX" not in json.dumps(resp)
