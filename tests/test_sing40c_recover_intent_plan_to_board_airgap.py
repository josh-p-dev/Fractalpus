"""SING-40C tests: budget-aware detect cache, trigger airgap status & plan-to-board SmartScript."""

from __future__ import annotations

import importlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus.intent_archaeology.airgap import (
    AIRGAP_REL_DIR,
    AirgapViolationError,
    assert_public_plan_airgap,
    verify_public_plan_airgap,
)
from fractalpus.intent_archaeology.harvesters import (
    DETECT_CACHE_FILENAME,
    HarvestedPromptV1,
    detect_unmined_repo_intent,
)
from fractalpus.recover_intent.session_trigger import (
    evaluate_and_trigger_recover_intent,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAN_TO_BOARD_PACK = REPO_ROOT / "smartscripts" / "packs" / "plan-to-board.smartscript.json"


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
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-m", "init").returncode == 0
    return repo


def _empty_stores(tmp_path: Path) -> dict[str, Path]:
    ag = tmp_path / "empty_ag"
    cc = tmp_path / "empty_cc"
    cx = tmp_path / "empty_cx"
    for d in (ag, cc, cx):
        d.mkdir(parents=True, exist_ok=True)
    return {"antigravity": ag, "claude_code": cc, "codex_cli": cx}


def test_exhausted_detect_cache_refreshes_on_larger_budget_and_no_cache(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "budget_repo")
    stores = _empty_stores(tmp_path)

    # First, seed the cache cleanly so extra_roots_key matches real probe computation.
    first = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=20.0,
        use_cache=False,
        write_cache=True,
    )
    assert first.cache_hit is False
    cache_file = repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME
    assert cache_file.is_file()

    # Mark cached entry as budget_exhausted at 20.0ms.
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    cached["budget_exhausted"] = True
    cached["time_budget_ms"] = 20.0
    cached["cached_at_epoch"] = time.time()
    cache_file.write_text(json.dumps(cached), encoding="utf-8")

    # Equal budget within negative TTL -> still served as cache hit.
    same_budget = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=20.0,
        use_cache=True,
        write_cache=False,
    )
    assert same_budget.cache_hit is True
    assert same_budget.budget_exhausted is True

    # Strictly larger budget -> MUST refuse exhausted cache hit and refresh cleanly!
    larger_budget = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=True,
        write_cache=True,
    )
    assert larger_budget.cache_hit is False
    assert larger_budget.time_budget_ms == 500.0
    assert larger_budget.budget_exhausted is False

    refreshed = json.loads(cache_file.read_text(encoding="utf-8"))
    assert refreshed["time_budget_ms"] == 500.0
    assert refreshed["budget_exhausted"] is False

    # Legacy exhausted cache without time_budget_ms -> MUST also refuse hit on positive budget.
    refreshed["budget_exhausted"] = True
    refreshed.pop("time_budget_ms", None)
    refreshed["cached_at_epoch"] = time.time()
    cache_file.write_text(json.dumps(refreshed), encoding="utf-8")

    legacy_refresh = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=20.0,
        use_cache=True,
        write_cache=False,
    )
    assert legacy_refresh.cache_hit is False

    # Explicit use_cache=False always bypasses cache.
    bypass = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=False,
        write_cache=False,
    )
    assert bypass.cache_hit is False


def test_cli_detect_and_trigger_expose_no_cache_and_airgap_status(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "cli_status_repo")
    stores = _empty_stores(tmp_path)

    # Seed one matching Antigravity session so trigger actually executes sync_harvest & airgap lock.
    conv_logs = stores["antigravity"] / "conv-1" / ".system_generated" / "logs"
    conv_logs.mkdir(parents=True)
    (conv_logs / "transcript.jsonl").write_text(
        json.dumps({"role": "system", "content": f"Active Workspaces:\n- {repo}"}) + "\n"
        + json.dumps({"role": "user", "content": "Add health check endpoint.", "timestamp": "2026-06-01T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )

    rc_d = fractalpus_cli.main([
        "recover-intent",
        "detect",
        "--repo-root", str(repo),
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--no-cache",
        "--json",
    ])
    assert rc_d == 0
    out_d = json.loads(capsys.readouterr().out)
    assert out_d["ok"] is True
    assert out_d["cache_bypassed"] is True
    assert out_d["cache_hit"] is False
    assert out_d["should_trigger"] is True

    rc_t = fractalpus_cli.main([
        "recover-intent",
        "trigger",
        "--repo-root", str(repo),
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--mode", "sync_harvest",
        "--no-cache",
        "--json",
    ])
    assert rc_t == 0
    out_t = json.loads(capsys.readouterr().out)
    assert out_t["ok"] is True
    assert out_t["triggered"] is True
    assert out_t["cache_bypassed"] is True
    assert out_t["cache_hit"] is False
    assert out_t["airgap_verified"] is True
    assert out_t["airgap_status"] == "git_exclude_verified"

    # Direct Python API also exposes the same clean receipt fields on no-op.
    noop_receipt = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        use_cache=False,
        extra_roots=_empty_stores(tmp_path / "noop"),
    )
    assert noop_receipt.triggered is False
    assert noop_receipt.cache_bypassed is True
    assert noop_receipt.airgap_verified is False
    assert noop_receipt.airgap_status == "not_required"


def test_plan_to_board_smartscript_wired_and_fail_closed_airgap() -> None:
    assert PLAN_TO_BOARD_PACK.is_file()
    manifest = json.loads(PLAN_TO_BOARD_PACK.read_text(encoding="utf-8"))
    assert manifest["schema"] == "smartscript.v2"
    assert manifest["id"] == "plan-to-board"
    assert manifest["airgap_contract"]["fail_closed"] is True
    assert manifest["airgap_contract"]["max_violations_allowed"] == 0

    stages = {s["id"]: s for s in manifest["stages"]}
    # Every entrypoint MUST resolve to a real importable callable (zero shelfware).
    for stage in manifest["stages"]:
        mod_name, attr_name = stage["entrypoint"].split(":", 1)
        mod = importlib.import_module(mod_name)
        assert callable(getattr(mod, attr_name)), f"Non-callable entrypoint: {stage['entrypoint']}"

    # Board write MUST depend strictly on fail-closed airgap assertion, which depends on verify_public_plan_airgap.
    assert "stage_4_assert_public_plan_airgap" in stages["stage_5_board_apply_plan"]["depends_on"]
    assert "stage_3_verify_public_plan_airgap" in stages["stage_4_assert_public_plan_airgap"]["depends_on"]
    assert stages["stage_3_verify_public_plan_airgap"]["entrypoint"] == (
        "fractalpus.intent_archaeology.airgap:verify_public_plan_airgap"
    )

    # Construct synthetic leaks via string concatenation for Bucket-A repo hygiene.
    synth_secret = "sk-or-v1-" + "11223344556677889900abcdef"
    synth_win_home = "C:" + "\\Users\\" + "sampledev\\keys.env"
    synth_posix_home = "/home/" + "sampledev/.env"
    raw_prompts = [
        HarvestedPromptV1(
            prompt_id="ag:s1",
            source_harness="antigravity",
            session_id="sess-1",
            timestamp_utc="2026-06-01T00:00:00Z",
            text="Please stop silently skipping failed signature checks in our billing webhook handler.",
            char_len=82,
        )
    ]

    clean_plan = {
        "schema_version": "BoardApplyPlanV1",
        "epic": {"title": "Harden webhook signature verification"},
        "issues": [
            {
                "title": "Enforce HMAC verification on inbound billing events",
                "body": "Reject unsigned requests with HTTP 401 and add regression coverage.",
            }
        ],
    }
    verdict_clean = verify_public_plan_airgap(clean_plan, raw_prompts)
    assert verdict_clean.ok is True
    assert verdict_clean.violations == ()
    assert assert_public_plan_airgap(clean_plan, raw_prompts).ok is True

    leaky_plan = {
        "issues": [
            {
                "title": "Leak probe",
                "body": (
                    f"key={synth_secret} path={synth_win_home} alt={synth_posix_home} "
                    "silently skipping failed signature checks in our billing webhook handler"
                ),
            }
        ]
    }
    verdict_leaky = verify_public_plan_airgap(leaky_plan, raw_prompts)
    assert verdict_leaky.ok is False
    codes = {v.code for v in verdict_leaky.violations}
    assert "SECRET_LEAK" in codes
    assert "LOCAL_HOME_PATH_LEAK" in codes
    assert "RAW_PROMPT_NGRAM_LEAK" in codes
    with pytest.raises(AirgapViolationError):
        assert_public_plan_airgap(leaky_plan, raw_prompts)
