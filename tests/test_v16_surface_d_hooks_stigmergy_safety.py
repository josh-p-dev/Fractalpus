"""Behavioral verification tests for Surface D (Epic #3724 / Issue #3728).

Covers real public behavior across all 7 Surface D deliverables:
1. Universal safety hook (PS variable refs, read-only search patterns, secret denials, Blood parity).
2. Stigmergy shell-noise filter (post-tool suppression & pre-invocation read-side filtering).
3. SmartScript ad-hoc interceptor read-only search/inspect exemptions.
4. Topology guard parity (zero file-count cliffs, no sniper_max_files).
5. V16 structural gates (L0 launch-sniper block, --no-gh-issue block & exemptions).
6. Plan contract gate exemptions (briefs/, *_brief.md, deliverable.md) & trust boundaries.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.adhoc_interceptor import (
    _is_readonly_search_or_inspect_command,
    evaluate_shell_command,
)
from fractalpus.stigmergic_bus_bridge import (
    StigmergicBusBridge,
    _is_noisy_stigmergy_attract_key,
)
from hooks import guard_universal_safety as safety
from hooks import post_tool_use_dispatcher as ptu
from hooks.guards import _responses, _topology, plan_contract_gate
from hooks.guards.topology_ceiling import _detect_illegal_tier_launch

REPO_ROOT = Path(__file__).resolve().parents[1]


# ============================================================================
# 1. Universal Safety Hook + Blood Policy Parity
# ============================================================================


@pytest.mark.parametrize(
    "cmd",
    [
        "$s.key",
        "Write-Output $obj.key",
        "Write-Output $item.pem",
        "if ($obj.key -eq 1) { Write-Output 'ok' }",
        'git grep -n "\\.key"',
        'rg "\\.pem"',
        'Select-String -Pattern "\\.key" -Path fractalpus/',
    ],
)
def test_safety_allows_ps_var_refs_and_readonly_search_patterns(
    cmd: str, tmp_path: Path
) -> None:
    res = safety.evaluate_command(cmd, cwd=str(tmp_path))
    assert res["decision"] == "allow", f"Expected allow for {cmd!r}, got {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        "cat server.key",
        "type /etc/ssl/cert.pem",
        "cat foo.p12",
        "cat bar.pfx",
        "cat .env",
        "cat ~/.ssh/id_rsa",
        "cat credentials.json",
    ],
)
def test_safety_blocks_real_credential_and_key_paths(
    cmd: str, tmp_path: Path
) -> None:
    res = safety.evaluate_command(cmd, cwd=str(tmp_path))
    assert res["decision"] == "deny", f"Expected deny for {cmd!r}, got {res}"
    assert res.get("reason")


def test_blood_policy_safety_has_matching_var_stem_and_search_strip_helpers() -> None:
    blood_path = REPO_ROOT / "fractalpus-native" / "hooks" / "policy_safety.blood"
    text = blood_path.read_text(encoding="utf-8")
    assert "priv fn ps_is_shell_var_stem_before(" in text
    assert "priv fn ps_strip_readonly_search_pattern_args(" in text
    assert "!ps_is_shell_var_stem_before(" in text
    assert "ps_strip_readonly_search_pattern_args(" in text


# ============================================================================
# 2. Stigmergy Shell-Noise Filter
# ============================================================================


@pytest.mark.parametrize(
    "noisy_key",
    [
        "cmd:set-location",
        "cmd:write-host",
        "cmd:write-output",
        "cmd:git",
        "cmd:gh",
        "cmd:python",
        "cmd:python3",
        "cmd:rg",
        "cmd:grep",
        "cmd:select-string",
        "cmd:fractalpus",
        "tool:run_command",
        "tool:read_file",
        "",
    ],
)
def test_stigmergy_classifies_generic_shell_and_tool_keys_as_noisy(
    noisy_key: str,
) -> None:
    assert _is_noisy_stigmergy_attract_key(noisy_key) is True
    assert ptu._is_noisy_stigmergy_attract_key(noisy_key) is True


@pytest.mark.parametrize(
    "signal_key",
    [
        "file:hooks/guard_universal_safety.py",
        "organ:blood_verifier",
        "smartscript:gh_portal",
        "lane:surface-d",
    ],
)
def test_stigmergy_preserves_high_signal_attract_keys(signal_key: str) -> None:
    assert _is_noisy_stigmergy_attract_key(signal_key) is False
    assert ptu._is_noisy_stigmergy_attract_key(signal_key) is False


def test_ptu_suppresses_noisy_attract_deposits_but_keeps_repel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("FRACTALPUS_DISABLE_STIGMERGY_HOOKS", raising=False)

    # Noisy success -> suppressed (None)
    payload_noisy = {
        "cwd": str(tmp_path),
        "toolName": "run_command",
        "tool_input": {"CommandLine": "git status"},
        "tool_response": {"exitCode": 0, "stdout": "ok"},
    }
    assert ptu._record_stigmergic_feedback(payload_noisy, None, "run_command") is None

    # Noisy failure -> repel IS still recorded
    payload_repel = {
        "cwd": str(tmp_path),
        "toolName": "run_command",
        "tool_input": {"CommandLine": "git status"},
        "tool_response": {"exitCode": 1, "stderr": "fatal: error"},
    }
    repel_res = ptu._record_stigmergic_feedback(payload_repel, None, "run_command")
    assert isinstance(repel_res, dict) and repel_res.get("ok") is True

    # High-signal file success -> recorded
    payload_file = {
        "cwd": str(tmp_path),
        "toolName": "edit_file",
        "tool_input": {"Path": str(tmp_path / "hooks" / "guard_universal_safety.py")},
        "tool_response": {"ok": True},
    }
    file_res = ptu._record_stigmergic_feedback(payload_file, None, "edit_file")
    assert isinstance(file_res, dict) and file_res.get("ok") is True


def test_sense_pre_invocation_filters_noisy_attract_already_on_disk(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    bridge = StigmergicBusBridge(ops_dir, repo_id="test-repo", enabled=True, use_jev=False)

    # Seed disk with noisy attract keys + high-signal attract + actionable repel
    for noisy in ("cmd:set-location", "cmd:write-host", "cmd:git", "cmd:gh", "cmd:python", "tool:run_command"):
        bridge.blackboard.deposit(noisy, 1.0, kind="attract", agent_id="seed")
    bridge.blackboard.deposit("file:hooks/guards/_responses.py", 0.6, kind="attract", agent_id="seed")
    bridge.blackboard.deposit("organ:plan_gate", 0.5, kind="attract", agent_id="seed")
    bridge.blackboard.deposit("smartscript:auto_composer", 0.4, kind="attract", agent_id="seed")
    bridge.blackboard.deposit("lane:surface-d", 0.3, kind="attract", agent_id="seed")
    bridge.blackboard.deposit_repulsion("cmd:git", 1.2, agent_id="seed", reason="failed")

    sensed = bridge.sense_pre_invocation_context(max_chars=800, limit=6)
    block = sensed["block"]
    assert block.startswith("[STIGMERGY]")
    assert "attract:cmd:set-location" not in block
    assert "attract:cmd:write-host" not in block
    assert "attract:cmd:gh" not in block
    assert "attract:cmd:python" not in block
    assert "attract:tool:run_command" not in block

    for expected in (
        "repel:cmd:git",
        "attract:file:hooks/guards/_responses.py",
        "attract:organ:plan_gate",
        "attract:smartscript:auto_composer",
        "attract:lane:surface-d",
    ):
        assert expected in block, f"Missing {expected!r} in {block!r}"


# ============================================================================
# 3. SmartScript Read-Only Search / Inspect Exemption
# ============================================================================


@pytest.mark.parametrize(
    "cmd",
    [
        'git grep -n "rotate-shift"',
        'rg "shift-rotate"',
        'grep -rn "rotate-shift"',
        'Select-String -Pattern "rotate-shift"',
        'findstr "rotate-shift"',
        "git log -n 5",
        "git diff",
        "git show HEAD",
    ],
)
def test_adhoc_interceptor_allows_readonly_search_and_inspect(
    cmd: str, tmp_path: Path
) -> None:
    assert _is_readonly_search_or_inspect_command(cmd) is True
    decision = evaluate_shell_command(
        cmd,
        ws_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        mode="enforce",
        write_ledger=False,
    )
    assert decision.action == "allow", f"Expected allow for {cmd!r}, got {decision}"


@pytest.mark.parametrize(
    "cmd",
    [
        'git grep "rotate-shift"; Remove-Item foo',
        'rg "shift-rotate" && rm -rf bar',
        'git status',
        'git commit -m "msg"',
    ],
)
def test_adhoc_interceptor_does_not_exempt_chained_or_non_search_commands(
    cmd: str,
) -> None:
    assert _is_readonly_search_or_inspect_command(cmd) is False


# ============================================================================
# 4. Topology Guard Parity & V16 Structural Gates
# ============================================================================


def test_topology_messages_and_config_contain_no_file_count_cliffs() -> None:
    banned_fragments = (">= 5 files", "2-4 files", "1-20 files", "sniper_max_files")
    topo = _topology._clone_topology(_topology._DEFAULT_TOPOLOGY)

    texts = [
        _responses._build_pre_invocation_pulse("L0"),
        _responses._build_pre_invocation_pulse("L1"),
        _responses._build_pre_invocation_pulse("L2"),
        _responses._build_l2_pre_invocation_reminder(topo),
    ]
    for text in texts:
        for frag in banned_fragments:
            assert frag not in text, f"Found banned cliff fragment {frag!r} in {text!r}"

    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    assert "sniper_max_files" not in cfg.get("topology", {})
    assert "sniper_max_files" not in _topology._DEFAULT_TOPOLOGY


def test_l0_launch_sniper_blocked_but_help_allowed() -> None:
    hit = _detect_illegal_tier_launch(
        "L0",
        "fractalpus bus launch-sniper --sniper-file hooks/guards/_responses.py",
    )
    assert hit is not None
    assert hit[0] == "L0_SNIPER_FORBIDDEN"

    assert (
        _detect_illegal_tier_launch("L0", "fractalpus bus launch-sniper --help")
        is None
    )


@pytest.mark.parametrize("caller", ["L0", "L1", "L2"])
@pytest.mark.parametrize("subcmd", ["launch", "launch-one"])
def test_no_gh_issue_blocked_when_github_repo_configured(
    caller: str, subcmd: str
) -> None:
    next_level = {"L0": "L1", "L1": "L2", "L2": "L3"}[caller]
    cmd = f"fractalpus bus {subcmd} --level {next_level} --role builder --no-gh-issue"
    hit = _detect_illegal_tier_launch(caller, cmd, has_github_repo=True)
    assert hit is not None
    assert hit[0] == "NO_GH_ISSUE_FORBIDDEN"


@pytest.mark.parametrize(
    "cmd,emergency_flag",
    [
        ("fractalpus bus launch-one --level L1 rotate-shift --no-gh-issue", False),
        ("fractalpus bus launch-one --level L1 --role chief_of_staff --no-gh-issue", False),
        ("fractalpus bus launch-one --level L1 --role researcher --read-only --no-gh-issue", False),
        ("fractalpus bus launch-one --level L1 --role builder --no-gh-issue", True),
        ("FRACTALPUS_EMERGENCY_NO_GH_ISSUE=1 fractalpus bus launch-one --level L1 --role builder --no-gh-issue", False),
    ],
)
def test_no_gh_issue_exemptions_allowed(cmd: str, emergency_flag: bool) -> None:
    hit = _detect_illegal_tier_launch(
        "L0",
        cmd,
        has_github_repo=True,
        emergency_no_gh_issue=emergency_flag,
    )
    assert hit is None, f"Expected exemption for {cmd!r}, got {hit}"


# ============================================================================
# 5. Plan Contract Gate Exemptions
# ============================================================================


@pytest.mark.parametrize(
    "rel_path",
    [
        "briefs/wave1.md",
        "docs/briefs/surface_d.md",
        "surface_d_brief.md",
        "artifacts/lane_d_brief.md",
        "deliverable.md",
        "artifacts/deliverable.md",
    ],
)
def test_plan_contract_gate_exempts_briefs_and_deliverable(
    rel_path: str, tmp_path: Path
) -> None:
    assert plan_contract_gate._is_bootstrap_exempt_path(rel_path) is True

    # Enable gate enforcement on a fake workspace and verify real evaluate_pre_tool_use allows it
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"planning": {"enforce_plan_contract_gate": True}}),
        encoding="utf-8",
    )
    payload = {
        "cwd": str(tmp_path),
        "level": "L1",
        "toolName": "write_file",
        "toolInput": {"Path": str(tmp_path / rel_path), "Content": "# brief\n"},
    }
    assert plan_contract_gate.evaluate_pre_tool_use(payload) is None


def test_plan_contract_gate_still_protects_plan_contracts_dir(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    assert (
        plan_contract_gate._is_bootstrap_exempt_path(".ops/plan_contracts/wave1.json")
        is False
    )
    payload = {
        "cwd": str(tmp_path),
        "level": "L2",
        "toolName": "write_file",
        "toolInput": {
            "Path": str(tmp_path / ".ops" / "plan_contracts" / "wave1.json"),
            "Content": "{}",
        },
    }
    res = plan_contract_gate.evaluate_pre_tool_use(payload)
    assert isinstance(res, dict)
    assert res.get("decision") == "deny"
