"""Behavioral tests for R47.3 Anti-AdHoc SmartScript & CLI Organ Interceptor + Guard."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.smartscripts import adhoc_interceptor
from fractalpus.smartscripts.adhoc_interceptor import (
    clear_health_cache,
    evaluate_shell_command,
    get_smartscript_health,
)
from hooks import guards
from hooks.fractal_topology_guard import handle_payload
from hooks.guards.smartscript_adhoc_guard import evaluate_pre_tool_use
from hooks.pre_tool_use_dispatcher import dispatch_pre_tool_use

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = REPO_ROOT / "hooks" / "guards" / "smartscript_adhoc_guard.py"

SMARTSCRIPT_IDS: tuple[str, ...] = (
    "merge-closeout",
    "retire-and-prune",
    "seed-epic-tree",
    "pre-pr-verify",
    "ci-unblock",
    "shift-rotate",
)

EXPECTED_REPLACEMENTS: dict[str, tuple[str, str | None]] = {
    "merge-closeout": (
        "fractalpus smartscripts run merge-closeout --input repo_root=.",
        None,
    ),
    "retire-and-prune": (
        "fractalpus smartscripts run retire-and-prune --input repo_root=.",
        None,
    ),
    "seed-epic-tree": (
        "fractalpus smartscripts run seed-epic-tree --input repo_root=.",
        None,
    ),
    "pre-pr-verify": (
        "fractalpus smartscripts run pre-pr-verify --input repo_root=.",
        None,
    ),
    "ci-unblock": (
        "fractalpus smartscripts run ci-unblock --input repo_root=.",
        None,
    ),
    "shift-rotate": (
        "fractalpus smartscripts run shift-rotate --input repo_root=.",
        None,
    ),
    "fractalpus-status": ("fractalpus status --json", "fractalpus_status"),
    "fractalpus-architect-scan": ("fractalpus architect scan", "fractalpus_architect_scan"),
    "fractalpus-memory-query": ('fractalpus memory query "<topic>"', "fractalpus_memory_query"),
}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _seed_smartscripts_workspace(
    ws_root: Path,
    *,
    skill_overrides: dict[str, dict[str, Any]] | None = None,
    index_overrides: dict[str, dict[str, Any]] | None = None,
    omit_skills: set[str] | None = None,
    fractalpus_config: dict[str, Any] | None = None,
) -> Path:
    """Create a realistic tmp workspace with `.ops/smartscripts/` registry + manifests."""
    ops_dir = ws_root / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)

    omit = omit_skills or set()
    overrides = skill_overrides or {}
    idx_overrides = index_overrides or {}

    index_skills: list[dict[str, Any]] = []
    for skill_id in SMARTSCRIPT_IDS:
        if skill_id in omit:
            continue
        manifest = {
            "skill_id": skill_id,
            "version": "v1",
            "enabled": True,
            "degraded": False,
            "rollback_disabled": False,
            "health_state": "healthy",
        }
        manifest.update(overrides.get(skill_id, {}))

        idx_entry = {
            "skill_id": skill_id,
            "active_version": "v1",
            "health_state": manifest.get("health_state", "healthy"),
        }
        idx_entry.update(idx_overrides.get(skill_id, {}))
        index_skills.append(idx_entry)

        skill_dir = ss_dir / skill_id
        _write_json(skill_dir / "active.json", {"active_version": "v1"})
        _write_json(skill_dir / "v1.manifest.json", manifest)

    _write_json(
        ss_dir / "capability_index.json",
        {"schema_version": "1.0", "skills": index_skills},
    )
    if fractalpus_config is not None:
        _write_json(ops_dir / "fractalpus.json", fractalpus_config)
    return ws_root


def _response_is_deny(resp: dict[str, Any]) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("decision") in ("deny", "block"):
        return True
    if resp.get("permissionDecision") == "deny":
        return True
    if resp.get("continue") is False:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict) and hso.get("permissionDecision") == "deny":
        return True
    return False


def _response_reason(resp: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("reason", "systemMessage", "permissionDecisionReason", "additionalContext"):
        val = resp.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        for key in ("permissionDecisionReason", "additionalContext"):
            val = hso.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    return "\n".join(parts)


@pytest.fixture
def smartscript_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_health_cache()
    for var in (
        "FRACTALPUS_ADHOC_INTERCEPTOR_MODE",
        "FRACTALPUS_ALLOW_ADHOC",
        "FRACTALPUS_EMERGENCY_DEBUG",
    ):
        monkeypatch.delenv(var, raising=False)
    # Default mode is now "advisory" (EI-5); opt in explicitly to test enforce-mode rules.
    monkeypatch.setenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", "enforce")
    ws = _seed_smartscripts_workspace(tmp_path / "repo")
    yield ws
    clear_health_cache()


# ---------------------------------------------------------------------------
# 1. 100% Accurate Interception across all 9 rules + exact 1-line replacement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected_rule", "command"),
    [
        # 1. merge-closeout
        (
            "merge-closeout",
            "gh pr merge 42 --squash --delete-branch; git worktree remove C:/wt/pr-42; git worktree prune",
        ),
        (
            "merge-closeout",
            "python -c \"import subprocess; subprocess.run(['gh','pr','merge','42','--squash']); subprocess.run(['git','worktree','remove','../wt'])\"",
        ),
        # 2. retire-and-prune
        (
            "retire-and-prune",
            "fractalpus bus retire conv-123; git worktree remove C:/wt/old && git worktree prune",
        ),
        (
            "retire-and-prune",
            "powershell -c \"ForEach-Object { fractalpus bus retire $_; git worktree remove ../wt-$_ }\"",
        ),
        # 3. seed-epic-tree
        (
            "seed-epic-tree",
            'for i in 1 2 3; do gh issue create --title "Sub $i" --body "work"; done',
        ),
        (
            "seed-epic-tree",
            'gh issue create --title "Epic" --body "a"; gh issue create --title "Sub 1" --body "b"',
        ),
        # 4. pre-pr-verify
        (
            "pre-pr-verify",
            "python scripts/anti_theater_guard.py && python scripts/check_public_hygiene.py && pytest -q",
        ),
        (
            "pre-pr-verify",
            "python scripts/check_public_hygiene.py; pytest tests/test_core.py",
        ),
        # 5. ci-unblock
        (
            "ci-unblock",
            "gh run view 999123 --log-failed; gh run rerun 999123 --failed",
        ),
        (
            "ci-unblock",
            "while true; do gh pr checks 55; sleep 15; done",
        ),
        # 6. shift-rotate
        (
            "shift-rotate",
            "python -c \"import json; d=json.load(open('.ops/shifts/s1.json')); d['status']='done'; json.dump(d,open('.ops/shifts/s1.json','w'))\"; fractalpus bus launch --role L1",
        ),
        (
            "shift-rotate",
            "powershell -c \"Set-Content .ops/shifts/SHIFT_HANDOFF.md 'done'; fractalpus bus retire old-shift\"",
        ),
        # 7. fractalpus status
        (
            "fractalpus-status",
            "python -c \"import json, glob; print([json.loads(open(p).read()) for p in glob.glob('.ops/shifts/*.json')])\"",
        ),
        (
            "fractalpus-status",
            "powershell -c \"Get-Content .ops/shifts/active.json | ConvertFrom-Json\"",
        ),
        # 8. fractalpus architect scan
        (
            "fractalpus-architect-scan",
            "python -c \"import ast, pathlib; print([(p, len(p.read_text().splitlines())) for p in pathlib.Path('.').rglob('*.py')])\"",
        ),
        (
            "fractalpus-architect-scan",
            "powershell -c \"Get-ChildItem -Recurse -Filter *.py | ForEach-Object { $_ | Measure-Object -Line }\"",
        ),
        # 9. fractalpus memory query
        (
            "fractalpus-memory-query",
            "python -c \"import pathlib; print([p for p in pathlib.Path('.ops/graveyard').rglob('*') if 'timeout' in p.read_text()])\"",
        ),
        (
            "fractalpus-memory-query",
            "powershell -c \"Get-ChildItem .ops/memory -Recurse | Select-String 'harvested_scars'\"",
        ),
    ],
)
def test_interception_all_nine_rules_and_exact_replacement(
    smartscript_ws: Path,
    expected_rule: str,
    command: str,
) -> None:
    decision = evaluate_shell_command(command, ws_root=smartscript_ws)
    assert decision.action == "deny", f"Expected deny for {expected_rule}, got {decision}"
    assert decision.matched is True
    assert decision.rule_id == expected_rule

    expected_cmd, expected_mcp = EXPECTED_REPLACEMENTS[expected_rule]
    if expected_rule == "merge-closeout":
        assert (decision.replacement_command or "").startswith(expected_cmd)
    else:
        assert decision.replacement_command == expected_cmd
    assert expected_cmd in decision.reason
    if expected_mcp is not None:
        assert decision.mcp_tool == expected_mcp
        assert expected_mcp in decision.reason
    assert decision.latency_ms >= 0.0


# ---------------------------------------------------------------------------
# 2. Fail-open when SmartScript is degraded / disabled / rollback / missing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "skill_overrides", "index_overrides", "omit_skills"),
    [
        ("degraded_manifest", {"merge-closeout": {"degraded": True}}, None, None),
        ("disabled_manifest", {"merge-closeout": {"enabled": False}}, None, None),
        ("rollback_disabled", {"merge-closeout": {"rollback_disabled": True}}, None, None),
        ("unhealthy_manifest", {"merge-closeout": {"health_state": "quarantined"}}, None, None),
        (
            "index_vs_manifest_disagreement",
            {"merge-closeout": {"degraded": True, "health_state": "healthy"}},
            {"merge-closeout": {"health_state": "healthy"}},
            None,
        ),
        ("missing_skill", None, None, {"merge-closeout"}),
    ],
)
def test_fail_open_when_smartscript_unhealthy_or_missing(
    tmp_path: Path,
    case_name: str,
    skill_overrides: dict[str, dict[str, Any]] | None,
    index_overrides: dict[str, dict[str, Any]] | None,
    omit_skills: set[str] | None,
) -> None:
    clear_health_cache()
    ws = _seed_smartscripts_workspace(
        tmp_path / case_name,
        skill_overrides=skill_overrides,
        index_overrides=index_overrides,
        omit_skills=omit_skills,
    )
    health = get_smartscript_health("merge-closeout", ws / ".ops")
    assert health.is_healthy is False

    cmd = "gh pr merge 42 --squash; git worktree remove C:/wt/pr-42; git worktree prune"
    decision = evaluate_shell_command(cmd, ws_root=ws)
    assert decision.action == "allow", f"Expected fail-open allow for {case_name}, got {decision}"
    assert decision.bypass_reason is not None
    clear_health_cache()


# ---------------------------------------------------------------------------
# 3. Bypass & Mode tests (markers, env vars, payload flags, advisory, off)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd_suffix", "env_override", "payload_override"),
    [
        (" --allow-adhoc", None, None),
        (" # allow-adhoc", None, None),
        (" # fractalpus:allow-adhoc", None, None),
        ("", {"FRACTALPUS_ALLOW_ADHOC": "1"}, None),
        ("", {"FRACTALPUS_EMERGENCY_DEBUG": "true"}, None),
        ("", None, {"allow_adhoc": True}),
    ],
)
def test_bypass_mechanisms_allow_and_record_reason(
    smartscript_ws: Path,
    cmd_suffix: str,
    env_override: dict[str, str] | None,
    payload_override: dict[str, Any] | None,
) -> None:
    base_cmd = "gh pr merge 77 --squash; git worktree remove ../wt-77; git worktree prune"
    decision = evaluate_shell_command(
        base_cmd + cmd_suffix,
        ws_root=smartscript_ws,
        env=env_override,
        payload=payload_override,
    )
    assert decision.action == "allow"
    assert decision.bypass_reason is not None


def test_advisory_and_off_modes_via_env_and_config(tmp_path: Path) -> None:
    clear_health_cache()
    cmd = "gh run view 12345 --log-failed; gh run rerun 12345 --failed"

    # Env advisory & off
    ws_env = _seed_smartscripts_workspace(tmp_path / "env_ws")
    adv = evaluate_shell_command(
        cmd,
        ws_root=ws_env,
        env={"FRACTALPUS_ADHOC_INTERCEPTOR_MODE": "advisory"},
    )
    assert adv.action == "advisory"
    assert adv.mode == "advisory"
    assert EXPECTED_REPLACEMENTS["ci-unblock"][0] in adv.reason

    off = evaluate_shell_command(
        cmd,
        ws_root=ws_env,
        env={"FRACTALPUS_ADHOC_INTERCEPTOR_MODE": "off"},
    )
    assert off.action == "allow"
    assert off.mode == "off"

    # .ops/fractalpus.json advisory & off
    ws_cfg_adv = _seed_smartscripts_workspace(
        tmp_path / "cfg_adv",
        fractalpus_config={"smartscripts": {"adhoc_interceptor": {"mode": "advisory"}}},
    )
    cfg_adv = evaluate_shell_command(cmd, ws_root=ws_cfg_adv)
    assert cfg_adv.action == "advisory"
    assert cfg_adv.mode == "advisory"

    ws_cfg_off = _seed_smartscripts_workspace(
        tmp_path / "cfg_off",
        fractalpus_config={"smartscripts": {"adhoc_interceptor": {"mode": "off"}}},
    )
    cfg_off = evaluate_shell_command(cmd, ws_root=ws_cfg_off)
    assert cfg_off.action == "allow"
    assert cfg_off.mode == "off"
    clear_health_cache()


# ---------------------------------------------------------------------------
# 4. 0% False-Positives on everyday commands, commit messages, canonical CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "benign_cmd",
    [
        "git status",
        "git diff --stat",
        "git log -n 10 --oneline",
        "git commit -m \"fix gh pr merge and git worktree remove and gh issue create\"",
        "gh pr create --title \"Handle gh run rerun\" --body \"Do not poll gh pr checks\"",
        "pytest -q tests/test_core.py",
        "pytest tests/",
        "python scripts/anti_theater_guard.py",
        "python scripts/check_public_hygiene.py",
        "cargo test --workspace",
        "blood build --release",
        "godot --headless --script res://tests/run.gd",
        "ls -la",
        "dir",
        "rg -n \"def evaluate\" fractalpus/",
        "Get-ChildItem -Path fractalpus",
        "Get-Content README.md",
        "cat orders.csv | wc -l",
        "Get-Content notes.txt | Measure-Object -Line",
        "get-content notes.txt | measure-object -line",
        "GET-CONTENT notes.txt | MEASURE-OBJECT -LINE",
        "Get-Content notes.txt | mEaSuRe-ObJeCt -LiNe",
        "fractalpus smartscripts run merge-closeout --input repo_root=.",
        "fractalpus status --json",
        "fractalpus architect scan",
        "fractalpus memory query \"timeout\"",
    ],
)
def test_zero_false_positives_on_benign_and_canonical_commands(
    smartscript_ws: Path,
    benign_cmd: str,
) -> None:
    decision = evaluate_shell_command(benign_cmd, ws_root=smartscript_ws)
    assert decision.action == "allow", f"False positive on {benign_cmd!r}: {decision}"
    assert decision.matched is False


@pytest.mark.parametrize("separator", [";", "&&", "||", "|", "&", "\n"])
@pytest.mark.parametrize("suffix", [
    r"Get-Content .ops\shifts\DONE.json | ConvertFrom-Json",
    r"Get-Content .ops\shifts\active.json | ConvertFrom-Json",
])
def test_canonical_prefix_does_not_exempt_chain(
    smartscript_ws: Path, separator: str, suffix: str,
) -> None:
    command = f"fractalpus status {separator} {suffix}"
    decision = evaluate_shell_command(command, ws_root=smartscript_ws)
    assert (decision.action, decision.rule_id) == ("deny", "fractalpus-status")


@pytest.mark.parametrize(
    "command",
    [
        "wc -l src/*.py",
        "Get-ChildItem -Recurse -Filter *.py | measure-object -line",
        "Get-ChildItem -Recurse -Filter *.py | MEASURE-OBJECT -LINE",
    ],
)
def test_line_count_with_architecture_intent(smartscript_ws: Path, command: str) -> None:
    decision = evaluate_shell_command(command, ws_root=smartscript_ws)
    assert (decision.action, decision.rule_id) == ("deny", "fractalpus-architect-scan")


@pytest.mark.parametrize(
    "expression",
    [
        "len(list(p.open()))",
        "sum(1 for _ in p.open())",
        "sum(1 for row in open(p, encoding='utf-8'))",
        "len(p.read_text(encoding='utf-8').splitlines())",
        "len(p.open().readlines())",
        r"p.read_text().count('\n')",
    ],
)
def test_recursive_python_line_counts(smartscript_ws: Path, expression: str) -> None:
    command = (
        'python -c "from pathlib import Path; '
        f"print([{expression} for p in Path('.').rglob('*.py')])\""
    )
    decision = evaluate_shell_command(command, ws_root=smartscript_ws, write_ledger=False)
    assert (decision.action, decision.rule_id) == ("deny", "fractalpus-architect-scan")


def test_recursive_readlines_on_file_handle(smartscript_ws: Path) -> None:
    command = (
        'python -c "from pathlib import Path\n'
        "for p in Path('.').rglob('*.py'):\n"
        '    with p.open() as f: print(len(f.readlines()))"'
    )
    decision = evaluate_shell_command(command, ws_root=smartscript_ws, write_ledger=False)
    assert (decision.action, decision.rule_id) == ("deny", "fractalpus-architect-scan")


@pytest.mark.parametrize(
    "expression",
    [
        "sum(1 for p in Path('.').rglob('*.md') if 'TODO' in p.read_text())",
        "sum(1 for p in Path('.').rglob('*.py') if 'TODO' in p.read_text().splitlines())",
        "sum(len(p.read_text()) for p in Path('.').rglob('*.py'))",
        "sum(1 for p in Path('.').rglob('*.py') for char in p.open().read())",
        "[(len(p.name), p.read_text().splitlines()) for p in Path('.').rglob('*.py')]",
    ],
)
def test_recursive_search_is_not_a_line_count(smartscript_ws: Path, expression: str) -> None:
    command = f'python -c "from pathlib import Path; print({expression})"'
    decision = evaluate_shell_command(command, ws_root=smartscript_ws, write_ledger=False)
    assert (decision.action, decision.matched) == ("allow", False)


def test_recursive_text_transform_latency() -> None:
    command = (
        'python -c "from pathlib import Path; '
        "print([len(p.read_text().strip().replace(' ','')) for p in Path('.').rglob('*.py')])\""
    )
    # Keep filesystem latency out of the matcher budget and tolerate scheduler jitter.
    samples = []
    for _ in range(7):
        decision = evaluate_shell_command(command, mode="enforce", env={}, write_ledger=False)
        assert (decision.action, decision.reason) == ("allow", "no rule matched")
        samples.append(decision.latency_ms)
    assert median(samples) < 2.0, samples


# ---------------------------------------------------------------------------
# 5. Capability Ledger Accounting, Zero Disk Writes on Benign, Secret Redaction
# ---------------------------------------------------------------------------


def test_capability_ledger_schema_zero_writes_and_secret_redaction(smartscript_ws: Path) -> None:
    ledger_path = smartscript_ws / ".ops" / "capability_ledger.jsonl"
    assert not ledger_path.exists()

    # Benign command -> ZERO disk writes
    benign = evaluate_shell_command("pytest -q tests/test_foo.py", ws_root=smartscript_ws)
    assert benign.action == "allow"
    assert not ledger_path.exists()

    # Denial and bypass both invoke only the interceptor.
    secret_ghp = "ghp_" + "1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    secret_sk = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz1234567890"
    secret_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    intercepted_cmd = (
        f"GH_TOKEN={secret_ghp} OPENAI_API_KEY={secret_sk} AUTH='{secret_bearer}' "
        "gh pr merge 99 --squash; git worktree remove ../wt-99; git worktree prune"
    )
    d_deny = evaluate_shell_command(intercepted_cmd, ws_root=smartscript_ws)
    assert d_deny.action == "deny"

    d_bypass = evaluate_shell_command(
        "gh pr merge 99 --squash; git worktree remove ../wt-99 # allow-adhoc",
        ws_root=smartscript_ws,
    )
    assert d_bypass.action == "allow"

    assert ledger_path.exists()
    raw_text = ledger_path.read_text(encoding="utf-8")
    assert secret_ghp not in raw_text
    assert secret_sk not in raw_text
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in raw_text

    rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert len(rows) == 2

    required_keys = {
        "schema_version",
        "timestamp_utc",
        "event_id",
        "capability_id",
        "kind",
        "state",
        "provenance",
        "detail",
    }
    for row in rows:
        assert required_keys.issubset(row.keys())
        assert row["schema_version"] == "1.0"

    assert rows[0]["detail"]["action"] == "intercepted_redirect"
    assert rows[1]["detail"]["bypass_reason"] == "command_bypass_flag"


@pytest.mark.parametrize("case", ["deny", "advisory", "bypass", "missing"])
def test_ledger_credits_only_interceptor(tmp_path: Path, case: str) -> None:
    target = "merge-closeout"
    ws = _seed_smartscripts_workspace(tmp_path, omit_skills={target} if case == "missing" else set())
    decision = evaluate_shell_command(
        "gh pr merge 42 --squash; git worktree prune",
        ws_root=ws,
        mode="advisory" if case == "advisory" else "enforce",
        env={"FRACTALPUS_ALLOW_ADHOC": "1"} if case == "bypass" else {},
    )
    assert decision.action == ("allow" if case in {"bypass", "missing"} else case)
    row = json.loads((ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8"))
    assert row["capability_id"] == "smartscript_adhoc_interceptor"
    assert row["state"] == "invoked"
    assert row["provenance"] != "live_execution"
    assert row["detail"]["target_id"] == target
    assert row["detail"]["decision"] == decision.action
    assert row["detail"]["mode"] == decision.mode
    assert row["detail"].get("bypass_reason") == decision.bypass_reason
    for key in ("estimated_tokens_saved", "estimated_usd_saved", "estimated_ms_saved"):
        assert key not in row["detail"] and key not in row


def test_contended_ledger_lock_never_waits(smartscript_ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = []
    sleeps = []

    def busy(fd: int, operation: int, *args: int) -> None:
        attempts.append(operation)
        raise BlockingIOError("ledger busy")

    if os.name == "nt":
        import msvcrt

        expected = msvcrt.LK_NBLCK
        monkeypatch.setattr(msvcrt, "locking", busy)
    else:
        import fcntl

        expected = fcntl.LOCK_EX | fcntl.LOCK_NB
        monkeypatch.setattr(fcntl, "flock", busy)
    monkeypatch.setattr(adhoc_interceptor.time, "sleep", sleeps.append)
    decision = evaluate_shell_command("gh pr merge 42; git worktree prune", ws_root=smartscript_ws)
    assert attempts == [expected]
    assert sleeps == []
    assert decision.action == "deny"
    assert (smartscript_ws / ".ops" / "capability_ledger.jsonl").read_bytes() == b""


@pytest.mark.parametrize("mode,bypass", [("enforce", False), ("advisory", False), ("enforce", True)])
def test_decision_latency_includes_append(
    smartscript_ws: Path, monkeypatch: pytest.MonkeyPatch, mode: str, bypass: bool,
) -> None:
    clock = 0.0
    wrote_ledger = False
    orig_write = os.write

    def timed_write(fd: int, data: bytes) -> int:
        nonlocal clock, wrote_ledger
        if b"smartscript_adhoc_interceptor" in data:
            clock += 0.005
            wrote_ledger = True
        return orig_write(fd, data)

    monkeypatch.setattr(adhoc_interceptor, "time", SimpleNamespace(perf_counter=lambda: clock))
    monkeypatch.setattr(os, "write", timed_write)
    decision = evaluate_shell_command(
        "gh pr merge 42; git worktree prune",
        ws_root=smartscript_ws, mode=mode, payload={"allow_adhoc": bypass},
    )
    assert wrote_ledger is True
    assert decision.action == ("allow" if bypass else "deny" if mode == "enforce" else "advisory")
    assert decision.latency_ms == pytest.approx(5.0)
    ledger_text = (smartscript_ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8")
    assert "smartscript_adhoc_interceptor" in ledger_text


# ---------------------------------------------------------------------------
# 6. Multi-Harness Guard + Real Topology/Dispatcher Integration + CLI Smoke
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("harness_name", "payload_builder"),
    [
        (
            "antigravity",
            lambda ws, cmd: {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": cmd, "Cwd": str(ws)},
                "cwd": str(ws),
            },
        ),
        (
            "codex_bash",
            lambda ws, cmd: {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "cwd": str(ws),
            },
        ),
        (
            "codex_pwsh",
            lambda ws, cmd: {
                "tool_name": "pwsh",
                "tool_input": {"command": cmd},
                "cwd": str(ws),
            },
        ),
        (
            "codex_execute_command",
            lambda ws, cmd: {
                "tool_name": "execute_command",
                "tool_input": {"command": cmd},
                "cwd": str(ws),
            },
        ),
        (
            "claude_code_bash",
            lambda ws, cmd: {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "cwd": str(ws),
            },
        ),
    ],
)
def test_multi_harness_evaluate_pre_tool_use(
    smartscript_ws: Path,
    harness_name: str,
    payload_builder: Any,
) -> None:
    bad_cmd = "gh pr merge 101 --squash; git worktree remove ../wt-101; git worktree prune"
    deny_resp = evaluate_pre_tool_use(payload_builder(smartscript_ws, bad_cmd))
    assert _response_is_deny(deny_resp), f"{harness_name} should deny: {deny_resp}"
    assert EXPECTED_REPLACEMENTS["merge-closeout"][0] in _response_reason(deny_resp)

    good_resp = evaluate_pre_tool_use(payload_builder(smartscript_ws, "git status"))
    assert not _response_is_deny(good_resp), f"{harness_name} should allow benign: {good_resp}"


def test_registered_advisory_defers_to_later_deny(
    smartscript_ws: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", "advisory")
    spec = next(s for s in guards.get_guards_for_phase("PreToolUse") if s.name == "smartscript_adhoc_guard")
    assert spec.priority == 45
    calls = []
    denial = {"decision": "deny", "reason": "downstream policy"}

    def deny_later(ctx: guards.GuardContext) -> dict[str, str]:
        calls.append(ctx.cmd_text)
        return denial

    downstream = guards.GuardSpec(
        name="downstream_policy",
        priority=46,
        phases=("PreToolUse",),
        handler=deny_later,
    )
    monkeypatch.setattr(
        guards,
        "get_guards_for_phase",
        lambda phase: sorted([s for s in (spec, downstream) if phase in s.phases], key=lambda s: (s.priority, s.name)),
    )

    command = "gh pr merge 42; git worktree prune"
    response = handle_payload({
        "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(smartscript_ws),
    })
    row = json.loads((smartscript_ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8"))
    assert row["detail"]["mode"] == "advisory"
    assert calls == [command]
    assert response == denial


def test_real_integration_topology_guard_and_dispatcher(smartscript_ws: Path) -> None:
    bad_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {
            "command": "gh pr merge 202 --squash; git worktree remove ../wt-202; git worktree prune",
        },
        "cwd": str(smartscript_ws),
    }
    topo_resp = handle_payload(bad_payload)
    assert _response_is_deny(topo_resp), f"topology guard should deny: {topo_resp}"
    assert EXPECTED_REPLACEMENTS["merge-closeout"][0] in _response_reason(topo_resp)

    disp_resp = dispatch_pre_tool_use(bad_payload)
    assert _response_is_deny(disp_resp), f"dispatcher should deny: {disp_resp}"
    assert EXPECTED_REPLACEMENTS["merge-closeout"][0] in _response_reason(disp_resp)

    benign_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git status"},
        "cwd": str(smartscript_ws),
    }
    assert not _response_is_deny(handle_payload(benign_payload))
    assert not _response_is_deny(dispatch_pre_tool_use(benign_payload))


def test_cli_stdin_json_smoke_subprocess(smartscript_ws: Path) -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {
            "command": "gh run view 777 --log-failed; gh run rerun 777 --failed",
        },
        "cwd": str(smartscript_ws),
    }
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-B", str(GUARD_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert _response_is_deny(parsed), f"CLI smoke should deny: {parsed}"
    assert EXPECTED_REPLACEMENTS["ci-unblock"][0] in _response_reason(parsed)
