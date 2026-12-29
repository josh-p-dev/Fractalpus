"""Gen3 Track B4 behavioral tests for adhoc_interceptor smartscript_depot delegation & fallback."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import adhoc_interceptor
from fractalpus.smartscripts.adhoc_interceptor import (
    build_interception_decision_receipt,
    clear_health_cache,
    distill_intercepted_trajectories,
    evaluate_shell_command,
    load_adhoc_intent_router_dag,
    route_command_3gear,
    suggest_smartscript_for_command,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
INTERCEPTOR_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "adhoc_interceptor.py"

SMARTSCRIPT_IDS: tuple[str, ...] = (
    "merge-closeout",
    "retire-and-prune",
    "seed-epic-tree",
    "pre-pr-verify",
    "ci-unblock",
    "shift-rotate",
)

REQUIRED_DISTILL_KEYS: frozenset[str] = frozenset(
    {
        "workflow_name",
        "commands_count",
        "trajectories_count",
        "clusters_count",
        "compiled_dags",
        "compiled_dag",
        "dag_sha256",
        "replay_verified",
        "replay_receipt",
        "persisted_paths",
        "rejected_unverified",
        "rejected_unsupported_shell",
        "blocked_tier_b",
        "decision_contract",
        "decision_effect",
    }
)

EXPECTED_EXPORT_SYMBOLS: tuple[str, ...] = (
    "HAS_SMARTSCRIPT_DEPOT",
    "SMARTSCRIPT_DEPOT_VERSION",
    "VALID_MODES",
    "SmartScriptHealth",
    "SmartScriptHealthCache",
    "InterceptionRule",
    "InterceptionDecision",
    "CommandSegment",
    "CommandFacts",
    "ThreeGearRouteReceipt",
    "clear_health_cache",
    "get_smartscript_health",
    "strip_quoted_message_args",
    "extract_command_facts",
    "load_adhoc_intent_router_dag",
    "route_command_3gear",
    "build_interception_decision_receipt",
    "evaluate_shell_command",
    "suggest_smartscript_for_command",
    "distill_intercepted_trajectories",
    "INTERCEPTION_RULES",
    "CURATED_PORTAL_PACK_IDS",
    "get_curated_portal_pack",
    "match_curated_portal_for_command",
    "validate_curated_portal_packs",
)

DEPOT_MODULES: tuple[str, ...] = (
    "smartscript_depot",
    "smartscript_depot.core",
    "smartscript_depot.core.verdicts",
    "smartscript_depot.core.registry",
    "smartscript_depot.frontier",
    "smartscript_depot.frontier.distill",
)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _seed_workspace(ws_root: Path) -> Path:
    ss_dir = ws_root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    index_skills: list[dict[str, Any]] = []
    for skill_id in SMARTSCRIPT_IDS:
        index_skills.append(
            {"skill_id": skill_id, "active_version": "v1", "health_state": "healthy"}
        )
        skill_dir = ss_dir / skill_id
        _write_json(skill_dir / "active.json", {"active_version": "v1"})
        _write_json(
            skill_dir / "v1.manifest.json",
            {
                "skill_id": skill_id,
                "version": "v1",
                "enabled": True,
                "degraded": False,
                "rollback_disabled": False,
                "health_state": "healthy",
            },
        )
    _write_json(
        ss_dir / "capability_index.json",
        {"schema_version": "1.0", "skills": index_skills},
    )
    return ws_root


def _make_real_step_executor() -> Any:
    home_str = str(Path.home())

    def _exec(step: Any, _inputs: Any) -> dict[str, Any]:
        assert step.cli_anchor is not None
        argv = [str(a).replace("<USER_HOME>", home_str) for a in step.cli_anchor.argv]
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
        }

    return _exec


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_health_cache()
    for var in (
        "FRACTALPUS_ADHOC_INTERCEPTOR_MODE",
        "FRACTALPUS_ALLOW_ADHOC",
        "FRACTALPUS_EMERGENCY_DEBUG",
    ):
        monkeypatch.delenv(var, raising=False)
    root = _seed_workspace(tmp_path / "repo")
    yield root
    clear_health_cache()


# ---------------------------------------------------------------------------
# 1. Backend introspection & live smartscript_depot delegation
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not adhoc_interceptor.HAS_SMARTSCRIPT_DEPOT,
    reason="smartscript-depot not installed",
)
def test_smartscript_depot_backend_flags_live() -> None:
    assert adhoc_interceptor.HAS_SMARTSCRIPT_DEPOT is True
    assert isinstance(adhoc_interceptor.SMARTSCRIPT_DEPOT_VERSION, str)
    assert adhoc_interceptor.SMARTSCRIPT_DEPOT_VERSION.strip() != ""


def test_build_interception_decision_receipt_honesty_and_canonical_json() -> None:
    dry_receipt = build_interception_decision_receipt(
        action="deny",
        rule_id="merge-closeout",
        target_id="merge-closeout",
        replacement_command="fractalpus smartscripts run merge-closeout --input repo_root=.",
        latency_ms=0.25,
    )
    assert dry_receipt["decision_effect"]["provenance"] == "dry_run"
    assert dry_receipt["decision_effect"]["claimed_state"] == "INVOKED"
    assert dry_receipt["decision_effect"]["behavioral_delta"]["changed"] is False
    assert dry_receipt["decision_contract"]["producer_id"] == dry_receipt["decision_effect"]["producer_id"]

    # Self-certified consumer_receipt must NOT upgrade to EFFECTIVE/CONSUMED.
    producer_id = dry_receipt["decision_effect"]["producer_id"]
    self_receipt = build_interception_decision_receipt(
        action="deny",
        rule_id="merge-closeout",
        target_id="merge-closeout",
        replacement_command="fractalpus smartscripts run merge-closeout --input repo_root=.",
        latency_ms=0.25,
        consumer_receipt={
            "changed": True,
            "provenance": "live_execution",
            "certified_by": producer_id,
            "receipt_id": "self-1",
        },
    )
    assert self_receipt["decision_effect"]["claimed_state"] == "INVOKED"
    assert self_receipt["decision_effect"]["provenance"] == "dry_run"

    # Valid non-self live consumer receipt upgrades cleanly.
    live_deny = build_interception_decision_receipt(
        action="deny",
        rule_id="merge-closeout",
        target_id="merge-closeout",
        replacement_command="fractalpus smartscripts run merge-closeout --input repo_root=.",
        latency_ms=0.3,
        consumer_receipt={
            "changed": True,
            "provenance": "live_execution",
            "certified_by": "hooks.guards.smartscript_adhoc_guard",
            "before": "ad_hoc_shell",
            "after": "fractalpus smartscripts run merge-closeout --input repo_root=.",
            "receipt_id": "live-1",
        },
    )
    assert live_deny["decision_effect"]["provenance"] == "live_execution"
    assert live_deny["decision_effect"]["claimed_state"] == "EFFECTIVE"
    assert live_deny["decision_effect"]["identified_consumer"] != producer_id

    live_advisory = build_interception_decision_receipt(
        action="advisory",
        rule_id="pre-pr-full-gate",
        target_id="pre-pr-full-gate",
        replacement_command="fractalpus compose verify --input pre-pr-full-gate.portal.json",
        mode="advisory",
        latency_ms=0.3,
        consumer_receipt={
            "changed": True,
            "provenance": "live_execution",
            "certified_by": "hooks.guards.smartscript_adhoc_guard",
            "before": "ad_hoc_shell",
            "after": "fractalpus compose verify --input pre-pr-full-gate.portal.json",
            "receipt_id": "live-2",
        },
    )
    assert live_advisory["decision_effect"]["provenance"] == "live_execution"
    assert live_advisory["decision_effect"]["claimed_state"] == "CONSUMED"

    # Canonical serialization parity with smartscript_depot.core.verdicts when installed.
    if adhoc_interceptor.HAS_SMARTSCRIPT_DEPOT:
        verdicts = pytest.importorskip("smartscript_depot.core.verdicts")
        canonical = verdicts.canonical_json_dumps(live_deny)
        reordered = dict(reversed(list(live_deny.items())))
        assert canonical == verdicts.canonical_json_dumps(reordered)
        assert json.loads(canonical)["decision_effect"]["claimed_state"] == "EFFECTIVE"


def test_load_adhoc_intent_router_dag_loads_real_manifest() -> None:
    dag = load_adhoc_intent_router_dag(REPO_ROOT)
    assert isinstance(dag, dict)
    assert dag.get("id") == "adhoc-intent-router"
    nodes = dag.get("nodes")
    assert isinstance(nodes, list) and len(nodes) > 0
    node_ids = {n.get("id") for n in nodes if isinstance(n, dict)}
    assert "s0_lexical_extract" in node_ids
    assert "s0_exact_match" in node_ids


def test_distill_intercepted_trajectories_keys_honesty_and_unsafe_ops(tmp_path: Path) -> None:
    script = tmp_path / "echo_ok.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    cmd = f'"{sys.executable}" "{script}"'
    executor = _make_real_step_executor()
    live_outcomes = [
        {"exit_code": 0, "provenance": "live_execution"},
        {"exit_code": 0, "provenance": "live_execution"},
    ]

    # Real repeated CLI commands with live provenance compile and verify cleanly.
    res = distill_intercepted_trajectories(
        [cmd, cmd],
        workflow_name="b4_live_distill",
        store_dir=tmp_path / "live_store",
        min_support=2,
        observed_outcomes=live_outcomes,
        step_executor=executor,
    )
    assert REQUIRED_DISTILL_KEYS.issubset(res.keys())
    assert res["compiled_dag"] is not None
    assert res["replay_verified"] is True
    assert res["commands_count"] == 2
    assert isinstance(res["dag_sha256"], str) and len(res["dag_sha256"]) == 64

    # Synthetic / unverified observations fail closed (do not compile or claim live).
    for label, outcomes in (
        ("missing_outcomes", None),
        (
            "synthetic_outcomes",
            [
                {"exit_code": 0, "provenance": "synthetic"},
                {"exit_code": 0, "provenance": "synthetic"},
            ],
        ),
        (
            "dry_run_outcomes",
            [
                {"exit_code": 0, "provenance": "dry_run"},
                {"exit_code": 0, "provenance": "dry_run"},
            ],
        ),
    ):
        unv = distill_intercepted_trajectories(
            [cmd, cmd],
            workflow_name=f"b4_{label}",
            store_dir=tmp_path / label,
            min_support=2,
            observed_outcomes=outcomes,
            step_executor=executor,
        )
        assert REQUIRED_DISTILL_KEYS.issubset(unv.keys())
        assert unv["compiled_dag"] is None
        assert unv["replay_verified"] is False
        assert unv["decision_effect"]["provenance"] == "dry_run"
        assert unv["decision_effect"]["claimed_state"] == "INVOKED"

    # Unsafe shell operators (|, $(), backticks) are rejected.
    unsafe_cmds = [
        f"{cmd} | {cmd}",
        f'{cmd} "$(echo hi)"',
        f"{cmd} `echo hi`",
    ]
    unsafe_res = distill_intercepted_trajectories(
        unsafe_cmds,
        workflow_name="b4_unsafe_shell",
        store_dir=tmp_path / "unsafe_store",
        min_support=2,
        observed_outcomes=[
            {"exit_code": 0, "provenance": "live_execution"} for _ in unsafe_cmds
        ],
        step_executor=executor,
    )
    assert REQUIRED_DISTILL_KEYS.issubset(unsafe_res.keys())
    assert unsafe_res["compiled_dag"] is None
    assert len(unsafe_res["rejected_unsupported_shell"]) == len(unsafe_cmds)


# ---------------------------------------------------------------------------
# 2. Public API & escape-hatch behavior parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "benign_cmd",
    [
        "git status",
        'git grep "shift-rotate" fractalpus/',
        f'"{sys.executable}" -c "print(1 + 1)"',
    ],
)
def test_evaluate_shell_command_fast_allows_benign(ws: Path, benign_cmd: str) -> None:
    dec = evaluate_shell_command(benign_cmd, ws_root=ws)
    assert dec.action == "allow"
    assert dec.matched is False


def test_evaluate_shell_command_blocks_adhoc_and_honors_escape_hatches(ws: Path) -> None:
    adhoc_cmd = "gh pr merge 55 --squash && git worktree remove ../wt-55"

    blocked = evaluate_shell_command(adhoc_cmd, ws_root=ws)
    assert blocked.action == "deny"
    assert blocked.matched is True
    assert blocked.rule_id == "merge-closeout"

    allow_flag = evaluate_shell_command(f"{adhoc_cmd} # allow-adhoc", ws_root=ws)
    assert allow_flag.action == "allow"
    assert allow_flag.bypass_reason is not None

    allow_env = evaluate_shell_command(
        adhoc_cmd,
        ws_root=ws,
        env={"FRACTALPUS_ALLOW_ADHOC": "1"},
    )
    assert allow_env.action == "allow"
    assert allow_env.bypass_reason == "env_FRACTALPUS_ALLOW_ADHOC"

    raw_reason = evaluate_shell_command(
        f'{adhoc_cmd} # --raw-adhoc-reason "urgent release fix"',
        ws_root=ws,
    )
    assert raw_reason.action == "allow"
    assert raw_reason.bypass_reason == "raw_adhoc_reason"
    tickets_path = ws / ".ops" / "smartscripts" / "self_heal_tickets.jsonl"
    assert tickets_path.is_file()
    ticket = json.loads(tickets_path.read_text(encoding="utf-8").splitlines()[-1])
    assert ticket["rule_id"] == "merge-closeout"
    assert "urgent release fix" in ticket["reason"]


def test_suggest_smartscript_for_command_s0_exact(ws: Path) -> None:
    res = suggest_smartscript_for_command(
        "gh pr merge 12 --squash && git worktree remove ../wt-12",
        ws_root=ws,
        use_s1_jev=False,
    )
    assert res["matched"] is True
    assert res["match_tier"] == "s0_exact"
    assert res["target_id"] == "merge-closeout"


def test_route_command_3gear_s0_exact_lexical_and_benign(ws: Path) -> None:
    exact = route_command_3gear(
        "gh pr merge 12 --squash && git worktree remove ../wt-12",
        ws_root=ws,
        enable_s1=False,
        enable_s2=False,
    )
    assert exact.gear_used == "s0_exact"
    assert exact.matched is True
    assert exact.target_id == "merge-closeout"

    lexical = route_command_3gear(
        'git grep "shift-rotate" docs/',
        ws_root=ws,
        enable_s1=False,
        enable_s2=False,
    )
    assert lexical.gear_used == "s0_lexical"
    assert lexical.action == "allow"
    assert lexical.matched is False

    benign = route_command_3gear(
        "git status",
        ws_root=ws,
        enable_s1=False,
        enable_s2=False,
    )
    assert benign.action == "allow"
    assert benign.matched is False


def test_secret_redaction_in_ledger_ticket_and_receipt(ws: Path) -> None:
    tok_sk = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz123456"
    tok_ghp = "ghp_" + "1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    tok_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456"

    cmd = (
        f"OPENAI_API_KEY={tok_sk} GH_TOKEN={tok_ghp} AUTH='{tok_bearer}' "
        "gh pr merge 88 --squash && git worktree remove ../wt-88 "
        f'# --raw-adhoc-reason "leak check {tok_sk} {tok_ghp} {tok_bearer}"'
    )
    dec = evaluate_shell_command(cmd, ws_root=ws, write_ledger=True)
    assert dec.action == "allow"

    receipt = build_interception_decision_receipt(
        action="deny",
        rule_id="merge-closeout",
        target_id="merge-closeout",
        replacement_command=f"echo {tok_sk} {tok_ghp} {tok_bearer}",
    )

    ledger_text = (ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8")
    ticket_text = (
        ws / ".ops" / "smartscripts" / "self_heal_tickets.jsonl"
    ).read_text(encoding="utf-8")
    receipt_text = json.dumps(receipt)

    for surface_name, text in (
        ("ledger", ledger_text),
        ("ticket", ticket_text),
        ("receipt", receipt_text),
    ):
        assert tok_sk not in text, f"sk token leaked in {surface_name}"
        assert tok_ghp not in text, f"ghp token leaked in {surface_name}"
        assert "eyJhbGciOiJIUzI1NiJ9" not in text, f"Bearer token leaked in {surface_name}"


def test_all_exports_importable_and_expected_symbols_present() -> None:
    exported = set(adhoc_interceptor.__all__)
    for name in EXPECTED_EXPORT_SYMBOLS:
        assert name in exported, f"{name} missing from __all__"
        assert hasattr(adhoc_interceptor, name), f"{name} not importable from module"
        attr = getattr(adhoc_interceptor, name)
        assert attr is not None or name == "SMARTSCRIPT_DEPOT_VERSION"


# ---------------------------------------------------------------------------
# 3. Graceful optional-dependency fallback when smartscript_depot is absent
# ---------------------------------------------------------------------------


def test_graceful_fallback_without_smartscript_depot(
    ws: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mod_name in DEPOT_MODULES:
        monkeypatch.setitem(sys.modules, mod_name, None)

    temp_mod_name = "_adhoc_interceptor_no_depot_test"
    spec = importlib.util.spec_from_file_location(temp_mod_name, INTERCEPTOR_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[temp_mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        assert mod.HAS_SMARTSCRIPT_DEPOT is False
        assert mod.SMARTSCRIPT_DEPOT_VERSION is None

        dec_allow = mod.evaluate_shell_command("git status", ws_root=ws)
        assert dec_allow.action == "allow"

        dec_deny = mod.evaluate_shell_command(
            "gh pr merge 7 --squash && git worktree remove ../wt-7",
            ws_root=ws,
        )
        assert dec_deny.action == "deny"
        assert dec_deny.rule_id == "merge-closeout"

        receipt = mod.build_interception_decision_receipt(
            action="deny",
            rule_id="merge-closeout",
            target_id="merge-closeout",
            replacement_command="fractalpus smartscripts run merge-closeout --input repo_root=.",
            latency_ms=0.2,
        )
        assert receipt["decision_effect"]["provenance"] == "dry_run"
        assert receipt["decision_effect"]["claimed_state"] == "INVOKED"

        dag = mod.load_adhoc_intent_router_dag(REPO_ROOT)
        assert isinstance(dag, dict)
        assert dag.get("id") == "adhoc-intent-router"
        assert isinstance(dag.get("nodes"), list) and len(dag["nodes"]) > 0

        script = tmp_path / "fallback_ok.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        cmd = f'"{sys.executable}" "{script}"'
        distill = mod.distill_intercepted_trajectories(
            [cmd, cmd],
            workflow_name="b4_fallback_distill",
            store_dir=tmp_path / "fallback_store",
            min_support=2,
            observed_outcomes=[
                {"exit_code": 0, "provenance": "live_execution"},
                {"exit_code": 0, "provenance": "live_execution"},
            ],
            step_executor=_make_real_step_executor(),
        )
        assert REQUIRED_DISTILL_KEYS.issubset(distill.keys())
        assert distill["compiled_dag"] is not None
        assert distill["replay_verified"] is True
    finally:
        sys.modules.pop(temp_mod_name, None)
