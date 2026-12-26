"""Performance & accuracy benchmark for R47.3 Anti-AdHoc Interceptor + Guard (<2ms median)."""
from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.adhoc_interceptor import (
    clear_health_cache,
    evaluate_shell_command,
)
from hooks.guards.smartscript_adhoc_guard import evaluate_pre_tool_use

SMARTSCRIPT_IDS: tuple[str, ...] = (
    "merge-closeout",
    "retire-and-prune",
    "seed-epic-tree",
    "pre-pr-verify",
    "ci-unblock",
    "shift-rotate",
)


def _seed_bench_workspace(ws_root: Path) -> Path:
    ss_dir = ws_root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    skills: list[dict[str, Any]] = []
    for skill_id in SMARTSCRIPT_IDS:
        skills.append(
            {"skill_id": skill_id, "active_version": "v1", "health_state": "healthy"}
        )
        skill_dir = ss_dir / skill_id
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "active.json").write_text(
            json.dumps({"active_version": "v1"}) + "\n", encoding="utf-8"
        )
        (skill_dir / "v1.manifest.json").write_text(
            json.dumps(
                {
                    "skill_id": skill_id,
                    "version": "v1",
                    "enabled": True,
                    "degraded": False,
                    "rollback_disabled": False,
                    "health_state": "healthy",
                }
            )
            + "\n",
            encoding="utf-8",
        )
    (ss_dir / "capability_index.json").write_text(
        json.dumps({"schema_version": "1.0", "skills": skills}) + "\n",
        encoding="utf-8",
    )
    return ws_root


def _response_is_deny(resp: dict[str, Any]) -> bool:
    if resp.get("decision") in ("deny", "block") or resp.get("permissionDecision") == "deny":
        return True
    if resp.get("continue") is False:
        return True
    hso = resp.get("hookSpecificOutput")
    return isinstance(hso, dict) and hso.get("permissionDecision") == "deny"


def _build_corpus() -> tuple[list[tuple[str, str]], list[str]]:
    """Return (>=36 ad-hoc commands covering all 9 rules, >=80 benign commands) => >=116 total."""
    adhoc_base: list[tuple[str, str]] = [
        (
            "merge-closeout",
            "gh pr merge 42 --squash --delete-branch; git worktree remove ../wt-42; git worktree prune",
        ),
        (
            "merge-closeout",
            "python -c \"import subprocess; subprocess.run(['gh','pr','merge','43']); subprocess.run(['git','worktree','remove','../wt-43'])\"",
        ),
        (
            "retire-and-prune",
            "fractalpus bus retire conv-10; git worktree remove ../wt-10 && git worktree prune",
        ),
        (
            "retire-and-prune",
            "powershell -c \"ForEach-Object { fractalpus bus retire $_; git worktree prune }\"",
        ),
        (
            "seed-epic-tree",
            'for i in 1 2 3; do gh issue create --title "Task $i" --body "desc"; done',
        ),
        (
            "seed-epic-tree",
            'gh issue create --title "Epic" --body "a"; gh issue create --title "Sub" --body "b"',
        ),
        (
            "pre-pr-verify",
            "python scripts/anti_theater_guard.py && python scripts/check_public_hygiene.py && pytest -q",
        ),
        (
            "pre-pr-verify",
            "python scripts/check_public_hygiene.py; pytest tests/test_core.py",
        ),
        (
            "ci-unblock",
            "gh run view 888123 --log-failed; gh run rerun 888123 --failed",
        ),
        (
            "ci-unblock",
            "while true; do gh pr checks 77; sleep 10; done",
        ),
        (
            "shift-rotate",
            "python -c \"import json; d=json.load(open('.ops/shifts/s1.json')); d['status']='done'; json.dump(d,open('.ops/shifts/s1.json','w'))\"; fractalpus bus launch --role L1",
        ),
        (
            "shift-rotate",
            "powershell -c \"Set-Content .ops/shifts/SHIFT_HANDOFF.md 'done'; fractalpus bus retire old-shift\"",
        ),
        (
            "fractalpus-status",
            "python -c \"import json, glob; print([json.loads(open(p).read()) for p in glob.glob('.ops/shifts/*.json')])\"",
        ),
        (
            "fractalpus-status",
            "powershell -c \"Get-Content .ops/shifts/active.json | ConvertFrom-Json\"",
        ),
        (
            "fractalpus-architect-scan",
            "python -c \"import ast, pathlib; print([(p, len(p.read_text().splitlines())) for p in pathlib.Path('.').rglob('*.py')])\"",
        ),
        (
            "fractalpus-architect-scan",
            "powershell -c \"Get-ChildItem -Recurse -Filter *.py | ForEach-Object { $_ | Measure-Object -Line }\"",
        ),
        (
            "fractalpus-memory-query",
            "python -c \"import pathlib; print([p for p in pathlib.Path('.ops/graveyard').rglob('*') if 'scar' in p.read_text()])\"",
        ),
        (
            "fractalpus-memory-query",
            "powershell -c \"Get-ChildItem .ops/memory -Recurse | Select-String 'harvested_scars'\"",
        ),
    ]
    adhoc = adhoc_base * 2  # 36 ad-hoc commands

    benign_base: list[str] = [
        "git status",
        "git diff --stat",
        "git log -n 5 --oneline",
        "git branch -a",
        "git commit -m \"fix gh pr merge and git worktree remove\"",
        "gh pr create --title \"Update ci\" --body \"mentions gh run rerun\"",
        "pytest -q",
        "pytest tests/test_smoke.py -k fast",
        "python scripts/anti_theater_guard.py",
        "python scripts/check_public_hygiene.py",
        "cargo test --workspace",
        "cargo clippy --all-targets",
        "blood build --release",
        "blood test",
        "godot --headless --quit",
        "ls -la fractalpus/",
        "dir tests",
        "rg -n \"def evaluate\" fractalpus/",
        "Get-ChildItem -Path hooks/guards",
        "Get-Content AGENTS.md",
        "fractalpus status --json",
        "fractalpus architect scan",
        "fractalpus memory query \"timeout\"",
        "fractalpus evolve smartscripts run merge-closeout --inputs '{\"repo_root\":\".\"}'",
    ]
    benign = benign_base * 4  # 96 benign commands
    return adhoc, benign


def test_adhoc_interceptor_and_guard_benchmark_under_2ms(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    clear_health_cache()
    for var in (
        "FRACTALPUS_ADHOC_INTERCEPTOR_MODE",
        "FRACTALPUS_ALLOW_ADHOC",
        "FRACTALPUS_EMERGENCY_DEBUG",
    ):
        monkeypatch.delenv(var, raising=False)

    ws = _seed_bench_workspace(tmp_path / "bench_ws")
    adhoc_cases, benign_cases = _build_corpus()
    total_cases = len(adhoc_cases) + len(benign_cases)
    assert total_cases >= 100

    # Warm-up pass (populates stat-mtime cache)
    evaluate_shell_command("git status", ws_root=ws, write_ledger=False)
    evaluate_shell_command(adhoc_cases[0][1], ws_root=ws, write_ledger=False)
    evaluate_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(ws)}
    )

    # 1. Benchmark engine: evaluate_shell_command
    engine_latencies_ms: list[float] = []
    engine_adhoc_hits = 0
    engine_false_positives = 0

    for expected_rule, cmd in adhoc_cases:
        t0 = time.perf_counter()
        decision = evaluate_shell_command(cmd, ws_root=ws, write_ledger=False)
        engine_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if decision.action == "deny" and decision.rule_id == expected_rule:
            engine_adhoc_hits += 1

    for cmd in benign_cases:
        t0 = time.perf_counter()
        decision = evaluate_shell_command(cmd, ws_root=ws, write_ledger=False)
        engine_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if decision.action != "allow":
            engine_false_positives += 1

    engine_median_ms = statistics.median(engine_latencies_ms)

    # 2. Benchmark guard: evaluate_pre_tool_use
    guard_latencies_ms: list[float] = []
    guard_adhoc_hits = 0
    guard_false_positives = 0

    for _expected_rule, cmd in adhoc_cases:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(ws),
        }
        t0 = time.perf_counter()
        resp = evaluate_pre_tool_use(payload)
        guard_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if _response_is_deny(resp):
            guard_adhoc_hits += 1

    for cmd in benign_cases:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(ws),
        }
        t0 = time.perf_counter()
        resp = evaluate_pre_tool_use(payload)
        guard_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if _response_is_deny(resp):
            guard_false_positives += 1

    guard_median_ms = statistics.median(guard_latencies_ms)
    print(
        f"\n[r47.3-bench] cases={total_cases} "
        f"engine_median_ms={engine_median_ms:.4f}ms "
        f"guard_median_ms={guard_median_ms:.4f}ms"
    )

    assert engine_adhoc_hits == len(adhoc_cases), (
        f"Engine ad-hoc accuracy {engine_adhoc_hits}/{len(adhoc_cases)} < 100%"
    )
    assert engine_false_positives == 0, f"Engine false positives: {engine_false_positives}"
    assert guard_adhoc_hits == len(adhoc_cases), (
        f"Guard ad-hoc accuracy {guard_adhoc_hits}/{len(adhoc_cases)} < 100%"
    )
    assert guard_false_positives == 0, f"Guard false positives: {guard_false_positives}"
    assert engine_median_ms < 2.0, f"Engine median {engine_median_ms:.4f}ms >= 2.0ms"
    assert guard_median_ms < 2.0, f"Guard median {guard_median_ms:.4f}ms >= 2.0ms"
    clear_health_cache()
