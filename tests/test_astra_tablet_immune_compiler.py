"""Behavioral tests for Astra-to-Arrival-Tablet immune compilation and affordance unlocks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import time

import pytest

from fractalpus.astra_pool.dispatcher import (
    AstraMissionSpec,
    _record_audit,
    build_review_disposition,
)
from fractalpus.epistemic.arrival_tablets import (
    COMPILED_TABLETS_RELPATH,
    MAX_TABLET_BYTES,
    default_arrival_tablets,
    format_tablet_card,
    load_compiled_arrival_tablets,
    run_arrival_tablets,
    serialize_compiled_tablet,
)
from fractalpus.epistemic.capability_radar import (
    ActiveLaneContext,
    CapabilityBroadcastCard,
)
from fractalpus.epistemic.reopen_triggers import (
    ReopenCondition,
    ReopenTrigger,
    ReopenTriggerRegistry,
    detect_affordance_unlocks,
)
from fractalpus.mcp_server.tools import call_tool
from fractalpus.rsi.scar_compiler import (
    COMPILED_RULES_RELPATH,
    compile_scars_from_astra_report,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> tuple[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "runner.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "feat/runner")
    (repo / "src" / "runner.py").write_text(
        "import subprocess\n\ndef run(cmd):\n    return subprocess.run(cmd, shell=True)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feature")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return base_sha, head_sha


def test_astra_p0_report_compiles_rule_and_blocks_repeat_via_arrival_tablet(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    bad_file = repo / "src" / "runner.py"
    clean_file = repo / "src" / "safe.py"
    bad_file.write_text(
        "import subprocess\n\ndef run(cmd):\n    return subprocess.run(cmd, shell=True)\n",
        encoding="utf-8",
    )
    clean_file.write_text(
        "import subprocess\n\ndef run(argv):\n    return subprocess.run(argv, shell=False)\n",
        encoding="utf-8",
    )
    report = (
        "Verdict: FAIL\n\n"
        "[P0] Avoid shell=True in src/runner.py\n"
        "Scope: src/**\n"
        "```python\n"
        "subprocess.run(cmd, shell=True)\n"
        "```\n"
    )
    res = compile_scars_from_astra_report(
        report,
        repo_root=repo,
        source_pr="#2655",
        wave_id="rev64",
        emit_ledger=False,
    )
    assert res["promoted_count"] == 1
    assert res["compiled_tablets_count"] == 1
    assert (repo / COMPILED_RULES_RELPATH).is_file()
    tablet_file = repo / COMPILED_TABLETS_RELPATH
    assert tablet_file.is_file()

    saved = json.loads(tablet_file.read_text(encoding="utf-8"))
    tablet_spec = saved["tablets"][0]
    encoded = json.dumps(tablet_spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert len(encoded) < MAX_TABLET_BYTES
    assert len(format_tablet_card(tablet_spec).encode("utf-8")) < MAX_TABLET_BYTES

    t0 = time.perf_counter()
    hit = run_arrival_tablets(repo, target_paths=["src/runner.py"])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hit.verdict == "BLOCKED_P0"
    assert hit.blocked_p0 == 1
    assert elapsed_ms < 500.0
    assert any(d.tablet_id == tablet_spec["tablet_id"] and d.verdict == "BLOCKED_P0" for d in hit.diffs)

    # Same predicate passes clean code with zero false positives.
    clean = run_arrival_tablets(repo, target_paths=["src/safe.py"])
    assert clean.verdict == "CONFIRMED"
    assert clean.blocked_p0 == 0
    assert clean.falsified == 0

    # Zero-arg default_arrival_tablets() stays backward compatible.
    canonical_ids = {t.tablet_id for t in default_arrival_tablets()}
    assert tablet_spec["tablet_id"] not in canonical_ids
    with_compiled = {t.tablet_id for t in default_arrival_tablets(repo, include_compiled=True)}
    assert tablet_spec["tablet_id"] in with_compiled


def test_compiled_tablet_ast_import_guard_and_size_cap(tmp_path: Path) -> None:
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    compact = serialize_compiled_tablet(
        {
            "tablet_id": "T-ASTRA-IMPORTGUARD",
            "title": "H" * 500,
            "severity": "BLOCKED_P0",
            "falsifies_assumption": "No eager fractalpus import in hooks. " * 40,
            "expiry_utc": expiry,
            "language": "python",
            "kind": "ast_predicate",
            "pattern_or_ast_predicate": "ast:import:fractalpus",
            "affected_globs": ["hooks/**"],
            "source_pr": "#2655",
            "rule_id": "scar-rule-importguard",
        }
    )
    assert len(json.dumps(compact, sort_keys=True, separators=(",", ":")).encode("utf-8")) < MAX_TABLET_BYTES

    with pytest.raises(ValueError, match="exceeds 4096 bytes"):
        serialize_compiled_tablet(
            {
                **compact,
                "affected_globs": [f"pkg/sub_{i}/file_{i}.py" for i in range(250)],
            }
        )

    repo = tmp_path / "repo"
    (repo / "hooks").mkdir(parents=True)
    tablets_file = repo / COMPILED_TABLETS_RELPATH
    tablets_file.parent.mkdir(parents=True)
    tablets_file.write_text(json.dumps({"tablets": [compact]}), encoding="utf-8")

    (repo / "hooks" / "good.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import fractalpus\n"
        "try:\n"
        "    import fractalpus.opt\n"
        "except ImportError:\n"
        "    pass\n"
        "def run():\n"
        "    from fractalpus import cli\n"
        "    return cli\n",
        encoding="utf-8",
    )
    (repo / "hooks" / "bad.py").write_text("import fractalpus.cli\n", encoding="utf-8")

    assert run_arrival_tablets(repo, target_paths=["hooks/good.py"]).verdict == "CONFIRMED"
    assert run_arrival_tablets(repo, target_paths=["hooks/bad.py"]).verdict == "BLOCKED_P0"


def test_corrupt_compiled_tablets_store_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    store = repo / COMPILED_TABLETS_RELPATH
    store.parent.mkdir(parents=True)
    store.write_text("{not valid json", encoding="utf-8")

    loaded = load_compiled_arrival_tablets(repo)
    assert len(loaded) == 1
    assert loaded[0].severity == "BLOCKED_P0"
    report = run_arrival_tablets(repo, target_paths=["src/a.py"])
    assert report.verdict == "BLOCKED_P0"


def test_dispatcher_record_audit_emits_review_disposition_and_compiles_tablets(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha, head_sha = _init_repo(repo)
    mission = AstraMissionSpec(
        slot="audit-pr",
        mode="audit",
        cwd=repo,
        prompt="Inspect git diff main...HEAD",
        source_pr="#2655",
        compile_scars=True,
        output_path=tmp_path / "report.md",
    )
    result: dict = {
        "slot": "audit-pr",
        "mode": "audit",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "wave_id": "rev64",
        "exit_code": 0,
        "output_bytes": 120,
        "output_sha256": "abc",
    }
    fail_text = (
        "Verdict: FAIL\n\n"
        "[P0] Shell injection in src/runner.py\n"
        "Scope: src/**\n"
        "```python\n"
        "subprocess.run(cmd, shell=True)\n"
        "```\n"
    )
    _record_audit(mission, result, fail_text, "main", (head_sha, base_sha))
    disp = result["review_disposition"]
    assert disp["pr_id"] == "#2655"
    assert disp["reviewed_sha"] == head_sha
    assert disp["hold_merge"] is True
    assert disp["disposition"] == "repair_required"
    assert "src/runner.py" in disp["affected_claims"]
    assert disp["compiled_rule_ids"]
    assert disp["compiled_tablet_ids"]
    assert result["compiled_tablet_ids"] == disp["compiled_tablet_ids"]

    receipt = json.loads(Path(result["astra_receipt_path"]).read_text(encoding="utf-8"))
    assert receipt["review_disposition"]["hold_merge"] is True
    assert receipt["review_disposition"]["compiled_tablet_ids"] == disp["compiled_tablet_ids"]

    # Empty or failed service never produces an approving PASS disposition.
    empty_disp = build_review_disposition(
        pr_id="#2655",
        reviewed_sha=head_sha,
        parsed={"verdict": "PASS"},
        exit_code=1,
        error="codex_failed",
    )
    assert empty_disp["hold_merge"] is True
    assert empty_disp["verdict"] != "PASS"
    assert empty_disp["disposition"] == "unverified_hold"

    # Clean PASS approves merge with zero compiled tablets.
    pass_disp = build_review_disposition(
        pr_id="#2655",
        reviewed_sha=head_sha,
        parsed={"verdict": "PASS", "p0_count": 0, "p1_count": 0},
        exit_code=0,
    )
    assert pass_disp["hold_merge"] is False
    assert pass_disp["disposition"] == "approve"
    assert pass_disp["compiled_tablet_ids"] == []


def test_reopen_registry_detects_affordance_unlocks_and_isolates_unrelated_lanes(
    tmp_path: Path,
) -> None:
    store = tmp_path / ".ops" / "reopen_triggers.jsonl"
    now = "2026-12-26T20:00:00Z"
    expiry = "2027-01-25T20:00:00Z"
    reg = ReopenTriggerRegistry(store)
    reg.register(
        ReopenTrigger(
            decision_id="dec-native-tablet",
            abandoned_option="native-gate",
            chosen_option="legacy_py_gate",
            reopen_conditions=(
                ReopenCondition(
                    dimension="latency",
                    operator="<",
                    threshold=5.0,
                    unit="ms",
                    metric_key="latency_ms",
                ),
            ),
            affected_globs=("fractalpus/epistemic/*.py",),
            runnable_probe_cmd=("lease-ownership", "59"),
            expiry_utc=expiry,
            abstraction_tags=("lease_ownership",),
            language="python",
            origin_lane="lane-epistemic",
            created_utc=now,
        )
    )
    card = CapabilityBroadcastCard(
        capability_id="immune-tablet-v2",
        measured_latency_ms=1.2,
        entry_command="fractalpus epistemic tablets --json",
        affected_domains=("epistemic",),
        supersedes=("legacy_py_gate",),
        affected_globs=("fractalpus/epistemic/*.py",),
        abstraction_tags=("stale_lease",),
        published_utc=now,
    )
    matching_lane = ActiveLaneContext(
        lane_id="lane-epistemic",
        open_files=("fractalpus/epistemic/arrival_tablets.py",),
        open_domains=("epistemic",),
        abstraction_tags=("pid_lease",),
        open_decision_ids=("dec-native-tablet",),
        active_implementations=("legacy_py_gate",),
    )
    unrelated_lane = ActiveLaneContext(
        lane_id="lane-docs",
        open_files=("docs/ROADMAP.md",),
        open_domains=("documentation",),
        abstraction_tags=("markdown_formatting",),
    )

    events = reg.detect_affordance_unlocks([card], [matching_lane, unrelated_lane], now_utc=now, persist=True)
    assert len(events) == 1
    evt = events[0]
    assert evt.lane_id == "lane-epistemic"
    assert evt.capability_id == "immune-tablet-v2"
    assert evt.one_line_alert.startswith("[AFFORDANCE_UNLOCK]")
    assert "\n" not in evt.one_line_alert
    assert evt.effective is False
    assert "trigger:dec-native-tablet" in evt.matched_reasons
    assert "abstraction:lease_ownership" in evt.matched_reasons
    assert "supersedes:legacy_py_gate" in evt.matched_reasons

    # Persisted events survive reload and convenience helper matches.
    reloaded = ReopenTriggerRegistry(store)
    assert len(reloaded.list_affordance_unlocks()) == 1
    via_helper = detect_affordance_unlocks(
        store,
        [card.to_dict()],
        [{"lane_id": "lane-other", "open_files": ["fractalpus/epistemic/x.py"]}],
        now_utc=now,
    )
    assert len(via_helper) == 1
    assert via_helper[0].lane_id == "lane-other"


def test_mcp_epistemic_tablets_and_reopen_radar_remain_compatible(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "clean.py").write_text("value = 42\n", encoding="utf-8")

    store = repo / ".ops" / "reopen_triggers.jsonl"
    now = "2026-12-26T20:00:00Z"
    expiry = "2027-01-25T20:00:00Z"
    reg = ReopenTriggerRegistry(store)
    reg.register(
        ReopenTrigger(
            decision_id="dec-mcp-compat",
            abandoned_option="opt-b",
            reopen_conditions=(ReopenCondition(dimension="latency", operator="<", threshold=5.0, metric_key="latency_ms"),),
            affected_globs=("src/*.py",),
            runnable_probe_cmd=("lease-ownership", "59"),
            expiry_utc=expiry,
            created_utc=now,
        )
    )
    reg.detect_affordance_unlocks(
        [{"capability_id": "cap-fast", "measured_latency_ms": 0.8, "affected_globs": ["src/*.py"], "entry_command": "check"}],
        [{"lane_id": "lane-a", "open_files": ["src/clean.py"], "open_decision_ids": ["dec-mcp-compat"]}],
        now_utc=now,
        persist=True,
    )

    tab_status = call_tool("epistemic_tablets", {"action": "status"}, repo_root=repo)
    assert tab_status["ok"] is True
    assert tab_status["tablet_count"] >= 6

    rr_status = call_tool("reopen_radar", {"action": "status"}, repo_root=repo)
    assert rr_status["ok"] is True
    assert rr_status["open_count"] == 1
    assert "dec-mcp-compat" in rr_status["open_decision_ids"]

    rr_list = call_tool("reopen_radar", {"action": "list"}, repo_root=repo)
    assert rr_list["ok"] is True
    assert rr_list["open_count"] == 1
