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


def _build_corpus() -> tuple[list[tuple[str, str]], list[str]]:
    """Return (>=36 ad-hoc commands covering all 9 rules, >=80 benign commands) => >=116 total."""
    adhoc: list[tuple[str, str]] = [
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
        ("merge-closeout", "gh pr merge --merge && git pull --ff-only"),
        ("merge-closeout", "gh pr merge 72 --rebase; gh issue close 71"),
        ("retire-and-prune", "git worktree prune && fractalpus bus retire stale"),
        ("retire-and-prune", "for b in old/*; do fractalpus bus retire $b; git branch -d $b; done"),
        ("seed-epic-tree", "Get-Content backlog.txt | ForEach-Object { gh issue create -t $_ -b '' }"),
        ("seed-epic-tree", "pwsh -Command 'gh issue create -t Root -b child --label epic'"),
        ("pre-pr-verify", "pytest tests && python -B scripts/anti_theater_guard.py --strict"),
        ("pre-pr-verify", "pwsh -Command 'ruff check .; python -m pytest'"),
        ("ci-unblock", "gh run list --status failure -L 1 --json databaseId | jq -r '.[0].databaseId' | xargs gh run rerun"),
        ("ci-unblock", "for ($i=0; $i -lt 5; $i++) { gh run view 45; Start-Sleep 2 }"),
        ("shift-rotate", "fractalpus bus retire overnight; 'done' | Out-File SHIFT_HANDOFF.md"),
        ("shift-rotate", "Set-Content pcp_card.json '{}'; fractalpus bus launch --role L2"),
        ("fractalpus-status", "until test -e DONE.json; do sleep 3; done"),
        ("fractalpus-status", "fractalpus status; Get-Content .ops/shifts/DONE.json | ConvertFrom-Json"),
        ("fractalpus-architect-scan", "find src -name '*.py' -print0 | xargs -0 wc -l"),
        ("fractalpus-architect-scan", "python -c \"import ast; print(ast.dump(ast.parse(open('mod.py').read())))\""),
        ("fractalpus-memory-query", "Get-Content .ops/graveyard/index.json"),
        ("fractalpus-memory-query", "Select-String -Path .ops/memory/*.md -Pattern race"),
    ]

    benign: list[str] = [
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
        # Single operations and quoted descriptions of compound workflows.
        "gh pr merge 14 --squash",
        "git worktree remove ../feature",
        "git worktree prune --dry-run",
        "git pull --ff-only",
        "git branch -d feature",
        "git worktree list --porcelain | grep branch",
        "gh issue close 93 --reason completed",
        "gh issue create --title 'Epic' --body 'Add a task'",
        "gh issue list --label epic --json title | jq '.[].title'",
        "gh pr checks 110 --watch",
        "gh run rerun 23 --failed",
        "gh run view --log-failed | head",
        "gh run list --status queued",
        "for branch in main dev; do gh run list --branch $branch; done",
        "gh pr edit --body 'gh issue create; gh issue create'",
        "git commit --message='pytest and check_public_hygiene.py'",
        "gh release create v2 --notes 'gh run view; gh run rerun'",
        "fractalpus bus retire task-1",
        "fractalpus bus launch --role L1",
        "fractalpus bus directory",
        "fractalpus bus inbox",
        "fractalpus board --help",
        "python -m fractalpus status",
        "fractalpus status && git status",
        "fractalpus memory query 'harvested_scars'",
        # Ordinary pipelines, data processing and workspace inspection.
        "cat orders.csv | wc -l",
        "Get-Content notes.txt | Measure-Object -Line",
        "Get-ChildItem -File | Measure-Object -Property Length -Sum",
        "Get-Content config.json | ConvertFrom-Json",
        "Get-ChildItem -Recurse -Filter *.py | Select-Object Name",
        "Get-Content .ops/shifts/CURRENT.md",
        "Test-Path .ops/shifts/DONE.json",
        "Set-Content .ops/shifts/active.json '{}'",
        "Get-ChildItem .ops/smartscripts | Sort-Object Name",
        "Select-String -Path README.md -Pattern import",
        "Get-Process | Where-Object CPU -gt 10",
        "Get-Date | Out-File build.log",
        "rg -n 'god_file|monolith' docs/",
        "find src -name '*.py' | sort",
        "cat logs/*.txt | grep ERROR | sort | uniq -c",
        "while test -e build.lock; do sleep 1; done",
        "for file in *.json; do jq . $file; done",
        "python -c \"import json; print(json.load(open('package.json')))\"",
        "python -c \"from pathlib import Path; print(Path('notes.md').read_text())\"",
        "python -c 'import os; print(os.getcwd())'",
        "python -m json.tool data.json",
        "pwsh -Command 'Get-Location'",
        "powershell -c 'Get-Content README.md | Select-Object -First 5'",
        # Standalone build and verification tools.
        "python -m pytest --collect-only",
        "python -m compileall hooks",
        "python -m pip check",
        "ruff check fractalpus/ tests/",
        "mypy hooks",
        "git diff --check && git status --short",
        "cargo fmt --check && cargo build",
        "npm run lint && npm test",
    ]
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
    cases: list[tuple[str | None, str]] = list(adhoc_cases)
    cases.extend((None, cmd) for cmd in benign_cases)
    assert len({cmd for _, cmd in cases}) == len(cases), "Duplicate benchmark commands"
    assert len(adhoc_cases) >= 36 and len(benign_cases) >= 80
    assert {rule for rule, _ in adhoc_cases} == {
        *SMARTSCRIPT_IDS, "fractalpus-status", "fractalpus-architect-scan", "fractalpus-memory-query",
    }

    # Use normal ledger writes for both entrypoints, including warm-up.
    for cmd in (benign_cases[0], adhoc_cases[0][1]):
        evaluate_shell_command(cmd, ws_root=ws)
        evaluate_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(ws)}
        )

    engine_ms: dict[str, list[float]] = {"allow": [], "deny": []}
    guard_ms: dict[str, list[float]] = {"allow": [], "deny": []}
    for expected_rule, cmd in cases:
        action = "deny" if expected_rule else "allow"
        t0 = time.perf_counter()
        decision = evaluate_shell_command(cmd, ws_root=ws)
        engine_ms[action].append((time.perf_counter() - t0) * 1000.0)
        assert (decision.action, decision.rule_id) == (action, expected_rule), cmd

        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(ws),
        }
        t0 = time.perf_counter()
        resp = evaluate_pre_tool_use(payload)
        guard_ms[action].append((time.perf_counter() - t0) * 1000.0)
        assert resp["decision"] == action, cmd
        if expected_rule:
            assert expected_rule in resp["reason"], cmd

    # Each deny, including warm-up, must actually append for both entrypoints.
    ledger = (ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in ledger.splitlines()]
    assert len(rows) == 2 * (len(adhoc_cases) + 1)
    assert all(row["detail"]["decision"] == "deny" for row in rows)
    clear_health_cache()
    medians = {}
    for entrypoint, timings in (("engine", engine_ms), ("guard", guard_ms)):
        for action, samples in timings.items():
            median_ms = statistics.median(samples)
            medians[entrypoint, action] = median_ms
            print(f"[r47.3-bench] {entrypoint} {action} cases={len(samples)} median={median_ms:.4f}ms")
    for (entrypoint, action), median_ms in medians.items():
        assert median_ms < 2.0, f"{entrypoint} {action} median {median_ms:.4f}ms >= 2.0ms"
