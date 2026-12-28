"""W1-A (#3405): Fail-closed 2-tier PlanContractV1 gate, trust boundaries, parity & SessionStart hydration."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.metacognition.gravity_well import evaluate_impulse_hook
from fractalpus.planner_council.contract import (
    compute_contract_sha256 as canonical_contract_sha256,
    compute_scope_digest as canonical_scope_digest,
    seal_plan_contract,
)
from hooks import pre_tool_use_dispatcher as dispatcher
from hooks import session_start
from hooks.guards import impulse_gate, plan_contract_gate

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_sealed_contract(
    *,
    work_id: str = "w1a-test",
    repo: str = "josh-p-dev/Fractalpus",
    base_sha: str = "a" * 40,
    owned_globs: list[str] | None = None,
    expiry: str = "2099-01-01T00:00:00Z",
    cross_family_sha256: str | None = None,
):
    globs = owned_globs or ["src/pkg/**"]
    return seal_plan_contract(
        work_id=work_id,
        repo=repo,
        base_sha=base_sha,
        owned_globs=globs,
        intent="W1-A parity test contract",
        alternatives_rejected=["No gate"],
        invariants=["Fail closed on invalid or drifted contract"],
        verification=["pytest tests/test_w1a_plan_contract_gate_and_hydration.py"],
        consumer_wiring_proof={
            "producer_paths": ["fractalpus/planner_council/contract.py"],
            "runtime_callers": ["hooks/pre_tool_use_dispatcher.py"],
            "autonomic_trigger": "PreToolUse",
        },
        council_seats=["architect", "skeptic"],
        independent_verifier="astra",
        a2_skeptic_verdict="SEALED",
        expiry=expiry,
        cross_family_sha256=cross_family_sha256,
    )


def _setup_ws(tmp_path: Path, *, enforce_plan_contract_gate: bool = True) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    if enforce_plan_contract_gate:
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"planning": {"enforce_plan_contract_gate": True}}),
            encoding="utf-8",
        )
    return tmp_path


def test_python_isolated_stdlib_safety() -> None:
    gate_path = REPO_ROOT / "hooks" / "guards" / "plan_contract_gate.py"
    ss_path = REPO_ROOT / "hooks" / "session_start.py"
    probe = (
        "import importlib.util, sys; "
        f"p={str(gate_path)!r}; "
        "spec=importlib.util.spec_from_file_location('plan_contract_gate', p); "
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
        "bad=[k for k in sys.modules if k=='fractalpus' or k.startswith('fractalpus.')]; "
        "assert not bad, f'forbidden imports: {bad}'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", probe],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout

    ss_probe = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(ss_path), "--self-test"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert ss_probe.returncode == 0, ss_probe.stderr or ss_probe.stdout
    assert "PASS" in ss_probe.stdout


def test_no_autonomic_reflex_dispatcher_references() -> None:
    for rel in (
        "hooks/guards/plan_contract_gate.py",
        "hooks/pre_tool_use_dispatcher.py",
        "hooks/session_start.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "AutonomicReflexDispatcher" not in text, rel


def test_wire_schema_parity_with_planner_council_contract(tmp_path: Path) -> None:
    contract = _make_sealed_contract(
        owned_globs=["hooks/**", "tests/**"],
        cross_family_sha256="b" * 64,
    )
    d = contract.to_dict()
    assert plan_contract_gate.compute_scope_digest(
        d["owned_globs"], d["work_id"], d["base_sha"]
    ) == canonical_scope_digest(d["owned_globs"], d["work_id"], d["base_sha"])
    assert plan_contract_gate.compute_contract_sha256(d) == canonical_contract_sha256(d)
    assert plan_contract_gate.validate_plan_contract_dict(d) == ()

    cpath = tmp_path / "contract_w1a.json"
    contract.save_atomic(cpath)
    ok, code, _ = plan_contract_gate.verify_contract_file(
        cpath,
        repo="josh-p-dev/Fractalpus",
        current_base_sha="a" * 40,
        target_paths=["hooks/guards/plan_contract_gate.py"],
    )
    assert ok and code == "ok"


@pytest.mark.parametrize(
    ("raw_path", "expected_code"),
    [
        (".ops/plan_contracts/c1.json", plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED),
        (".OPS\\Plan_Contracts\\c1.json", plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED),
        ("foo/../.ops/plan_contracts/c1.json", plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED),
        (".ops/plan_contracts/c1.json::$DATA", plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED),
        (".ops/scope_ledgers/wave1.json", plan_contract_gate.REASON_SCOPE_LEDGER_PROTECTED),
        (".ops\\scope_ledgers\\wave1.json:ads", plan_contract_gate.REASON_SCOPE_LEDGER_PROTECTED),
        (".ops/eval/gravity_well_interventions.jsonl", plan_contract_gate.REASON_GRAVITY_WELL_LOG_PROTECTED),
        (".OPS\\EVAL\\GRAVITY_WELL_INTERVENTIONS.JSONL", plan_contract_gate.REASON_GRAVITY_WELL_LOG_PROTECTED),
        ("src/app.py", None),
        (".ops/notes.json", None),
    ],
)
def test_protected_path_classification_parity(raw_path: str, expected_code: str | None) -> None:
    norm = plan_contract_gate.normalize_guard_path(raw_path)
    assert plan_contract_gate.classify_protected_path(norm) == expected_code


def test_agent_writes_to_protected_paths_denied_and_reads_allowed(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    for rel, expected_code in (
        (".ops/plan_contracts/fake.json", plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED),
        (".ops/scope_ledgers/fake.json", plan_contract_gate.REASON_SCOPE_LEDGER_PROTECTED),
        (".ops/eval/gravity_well_interventions.jsonl", plan_contract_gate.REASON_GRAVITY_WELL_LOG_PROTECTED),
    ):
        deny = plan_contract_gate.evaluate_pre_tool_use(
            {"cwd": str(ws), "toolName": "write_file", "toolInput": {"Path": str(ws / rel)}}
        )
        assert deny is not None and deny["decision"] == "deny"
        assert expected_code in deny["reason"]

        sh_deny = plan_contract_gate.evaluate_pre_tool_use(
            {"cwd": str(ws), "toolName": "run_command", "toolInput": {"CommandLine": f"echo x > {rel}"}}
        )
        assert sh_deny is not None and sh_deny["decision"] == "deny"
        assert expected_code in sh_deny["reason"]

        # Read-only shell inspection MUST stay allowed
        sh_allow = plan_contract_gate.evaluate_pre_tool_use(
            {"cwd": str(ws), "toolName": "run_command", "toolInput": {"CommandLine": f"cat {rel}"}}
        )
        assert sh_allow is None


def test_bootstrap_exemptions_allow_except_protected_subpaths(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    for rel in (
        "implementation_plan.md",
        "plan.md",
        ".ops/CURRENT.md",
        "SHIFT_HANDOFF.md",
        "DONE.json",
    ):
        res = plan_contract_gate.evaluate_pre_tool_use(
            {"cwd": str(ws), "toolName": "write_file", "toolInput": {"Path": str(ws / rel)}}
        )
        assert res is None, f"Expected bootstrap allow for {rel}, got {res}"


def test_tier1_allows_many_single_subsystem_files_without_file_count_cutoff(tmp_path: Path) -> None:
    """#3692: Even with enforce_plan_contract_gate=True, editing 10 or 50 disjoint
    single-subsystem files must NEVER trigger file_count_gt_5 / Tier-2 deny."""
    ws = _setup_ws(tmp_path, enforce_plan_contract_gate=True)
    wave_cid = "11111111-1111-1111-1111-111111111111"
    written_paths = [ws / "src" / f"f{i}.py" for i in range(1, 51)]
    for i, target_path in enumerate(written_paths, start=1):
        res = plan_contract_gate.evaluate_pre_tool_use(
            {
                "cwd": str(ws),
                "conversationId": wave_cid,
                "toolName": "edit_file",
                "toolInput": {"Path": str(target_path)},
            }
        )
        assert res is None, f"Single-subsystem file {i} should allow without file-count cutoff: {res}"

    ledger = json.loads((ws / ".ops" / "scope_ledgers" / f"{wave_cid}.json").read_text(encoding="utf-8"))
    assert ledger["next_seq"] == len(written_paths) + 1
    assert len(ledger["entries"]) == len(written_paths)
    assert ledger["tier2_required"] is False
    assert "file_count_gt_5" not in ledger["tier2_reasons"]

    # Protected writes to .ops/plan_contracts/** must still fail-closed.
    deny_prot = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": wave_cid,
            "toolName": "write_file",
            "toolInput": {"Path": str(ws / ".ops" / "plan_contracts" / "forged.json")},
        }
    )
    assert deny_prot is not None and deny_prot["decision"] == "deny"
    assert plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED in deny_prot["reason"]


def test_scope_ledger_corruption_and_seq_gap_fail_closed(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    ledger_dir = ws / ".ops" / "scope_ledgers"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    cid = "22222222-2222-2222-2222-222222222222"

    # Corrupt JSON
    lpath = ledger_dir / f"{cid}.json"
    lpath.write_text("{not-json", encoding="utf-8")
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {"cwd": str(ws), "conversationId": cid, "toolName": "edit_file", "toolInput": {"Path": str(ws / "src" / "a.py")}}
    )
    assert deny is not None and plan_contract_gate.REASON_SCOPE_LEDGER_CORRUPT in deny["reason"]

    # Sequence gap
    lpath.write_text(
        json.dumps(
            {
                "schema_version": "ScopeLedgerV1",
                "wave_key": cid,
                "next_seq": 4,
                "entries": [
                    {"seq": 1, "path": "src/a.py", "module": "src", "timestamp_utc": "2026-01-01T00:00:00Z"},
                    {"seq": 3, "path": "src/b.py", "module": "src", "timestamp_utc": "2026-01-01T00:00:00Z"},
                ],
                "canonical_files": ["src/a.py", "src/b.py"],
            }
        ),
        encoding="utf-8",
    )
    deny_gap = plan_contract_gate.evaluate_pre_tool_use(
        {"cwd": str(ws), "conversationId": cid, "toolName": "edit_file", "toolInput": {"Path": str(ws / "src" / "c.py")}}
    )
    assert deny_gap is not None and plan_contract_gate.REASON_SCOPE_LEDGER_SEQ_GAP in deny_gap["reason"]


def test_tier2_contract_verification_matrix(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    contracts_dir = ws / ".ops" / "plan_contracts"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    cid = "33333333-3333-3333-3333-333333333333"
    base_sha = "c" * 40
    contract = _make_sealed_contract(
        repo="josh-p-dev/Fractalpus",
        base_sha=base_sha,
        owned_globs=["src/pkg/**"],
    )
    contract.save_atomic(contracts_dir / "contract_w1a.json")

    # Valid Tier-2 (wave_kind != single_lane) -> ALLOW
    allow = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "wave_kind": "multi_lane",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "pkg" / "mod.py")},
        }
    )
    assert allow is None

    # Branch/rebase drift -> DENY with distinct code
    drift = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "wave_kind": "multi_lane",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": "d" * 40,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "pkg" / "mod.py")},
        }
    )
    assert drift is not None and plan_contract_gate.REASON_CONTRACT_BASE_SHA_DRIFT in drift["reason"]

    # Out-of-scope target -> DENY
    oos = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "wave_kind": "multi_lane",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "other" / "x.py")},
        }
    )
    assert oos is not None and plan_contract_gate.REASON_CONTRACT_SCOPE_VIOLATION in oos["reason"]

    # Repo mismatch -> DENY
    rm = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "wave_kind": "multi_lane",
            "repo": "other/repo",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "pkg" / "mod.py")},
        }
    )
    assert rm is not None and plan_contract_gate.REASON_CONTRACT_REPO_MISMATCH in rm["reason"]

    # Expired contract -> DENY
    expired_contract = _make_sealed_contract(
        repo="josh-p-dev/Fractalpus",
        base_sha=base_sha,
        owned_globs=["src/pkg/**"],
        expiry="2020-01-01T00:00:00Z",
    )
    (contracts_dir / "contract_w1a.json").unlink()
    expired_contract.save_atomic(contracts_dir / "contract_expired.json")
    exp_deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "wave_kind": "multi_lane",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "pkg" / "mod.py")},
        }
    )
    assert exp_deny is not None and plan_contract_gate.REASON_CONTRACT_EXPIRED in exp_deny["reason"]


def test_new_package_triggers_tier2_fail_closed(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": "44444444-4444-4444-4444-444444444444",
            "toolName": "write_file",
            "toolInput": {"Path": str(ws / "fractalpus" / "brand_new_pkg" / "__init__.py")},
        }
    )
    assert deny is not None and plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_dispatcher_and_impulse_gate_wire_plan_contract_gate(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    res = dispatcher.dispatch_pre_tool_use(
        {
            "cwd": str(ws),
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / ".ops" / "scope_ledgers" / "tamper.json"), "Content": "{}"},
            },
        },
        allow_native=False,
    )
    assert res.get("decision") == "deny"
    assert plan_contract_gate.REASON_SCOPE_LEDGER_PROTECTED in res.get("reason", "")

    ig_msg = impulse_gate.evaluate_impulse_gate(
        "write_file",
        {"Path": str(ws / ".ops" / "plan_contracts" / "forged.json")},
        cwd=ws,
    )
    assert plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED in ig_msg


def test_gravity_well_fails_closed_on_missing_or_corrupt_contract(tmp_path: Path) -> None:
    missing = evaluate_impulse_hook(
        {"proposed_action": {"kind": "edit", "target": "src/a.py"}},
        repo_root=tmp_path,
        contract_path=tmp_path / "does_not_exist.json",
    )
    assert missing["allowed"] is False
    assert missing["decision"] == "act"
    assert missing["s1_verdict"] == "FAIL"
    assert missing["reason"] == "contract_missing"

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{bad-json", encoding="utf-8")
    corrupt = evaluate_impulse_hook(
        {"proposed_action": {"kind": "edit", "target": "src/a.py"}},
        repo_root=tmp_path,
        contract_path=corrupt_path,
    )
    assert corrupt["allowed"] is False
    assert corrupt["decision"] == "act"
    assert corrupt["s1_verdict"] == "FAIL"

    # Malformed event triggers exception -> fail-closed (not fail-open!)
    err = evaluate_impulse_hook(None, repo_root=tmp_path)  # type: ignore[arg-type]
    assert err["allowed"] is False
    assert err["decision"] == "act"
    assert err["s1_verdict"] == "FAIL"


def test_session_start_autonomic_hydration_read_only_under_20ms(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    (ws / ".ops" / "intent_archaeology").mkdir(parents=True, exist_ok=True)
    (ws / ".ops" / "specialization").mkdir(parents=True, exist_ok=True)
    (ws / ".ops" / "intent_archaeology" / "detect_cache.json").write_text(
        json.dumps({"status": "ready", "count": 4}),
        encoding="utf-8",
    )
    (ws / ".ops" / "consent_state.json").write_text(
        json.dumps({"consent_state": "granted"}),
        encoding="utf-8",
    )
    (ws / ".ops" / "specialization" / "specialist_deltas.jsonl").write_text(
        json.dumps({"status": "ACTIVE"}) + "\n" + json.dumps({"status": "PROPOSED"}) + "\n",
        encoding="utf-8",
    )
    (ws / ".ops" / "reopen_radar.jsonl").write_text(
        json.dumps({"status": "reopened_for_trial"}) + "\n" + json.dumps({"status": "dormant"}) + "\n",
        encoding="utf-8",
    )

    # Run a warm pass after creating fixture files so Windows Defender first-open scan
    # does not skew the steady-state <20ms read-only budget measurement.
    digest = session_start.read_autonomic_hydration_digest(ws, budget_ms=20.0)
    samples_ms: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        digest = session_start.read_autonomic_hydration_digest(ws, budget_ms=20.0)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    best_ms = min(samples_ms)
    assert best_ms < 20.0, f"SessionStart hydration too slow: {samples_ms}"
    assert "intent_cache=ready(4)" in digest
    assert "consent=granted" in digest
    assert "specialist_deltas=1/2" in digest
    assert "reopen_radar=1/2" in digest


@pytest.mark.parametrize(
    "rel_path",
    [
        "hooks/guards/new_gate.py",
        "bus/launch.py",
        ".github/workflows/ci.yml",
    ],
)
def test_p1_1_architectural_edits_require_tier2_contract(tmp_path: Path, rel_path: str) -> None:
    ws = _setup_ws(tmp_path)
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": "55555555-5555-5555-5555-555555555555",
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / rel_path)},
        }
    )
    assert deny is not None and deny["decision"] == "deny", f"Expected Tier-2 deny for {rel_path}"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_p1_2_contract_work_id_mismatch_denied(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    contracts_dir = ws / ".ops" / "plan_contracts"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    base_sha = "e" * 40
    contract = _make_sealed_contract(
        work_id="other-work",
        repo="josh-p-dev/Fractalpus",
        base_sha=base_sha,
        owned_globs=["src/pkg/**"],
    )
    contract.save_atomic(contracts_dir / "contract_other.json")
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "work_id": "expected-work",
            "wave_kind": "multi_lane",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "pkg" / "mod.py")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_WORK_ID_MISMATCH in deny["reason"]


def test_p1_4_nested_cwd_walks_up_to_repo_root(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    nested = ws / "src" / "sub" / "deep"
    nested.mkdir(parents=True, exist_ok=True)
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(nested),
            "conversationId": "66666666-6666-6666-6666-666666666666",
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "hooks" / "guards" / "new_gate.py")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_p1_5_shift_card_without_wave_kind_defaults_multi_lane(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    cid = "77777777-7777-7777-7777-777777777777"
    (shifts_dir / f"{cid}.json").write_text(
        json.dumps({"level": "L2", "parent_cid": "parent-123", "epic": 3401}),
        encoding="utf-8",
    )
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "a.py")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_p1_6_new_package_latch_persists_after_dir_creation(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    contracts_dir = ws / ".ops" / "plan_contracts"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    cid = "88888888-8888-8888-8888-888888888888"
    base_sha = "f" * 40
    contract = _make_sealed_contract(
        work_id="new-pkg-work",
        repo="josh-p-dev/Fractalpus",
        base_sha=base_sha,
        owned_globs=["fractalpus/new_org/**"],
    )
    contract.save_atomic(contracts_dir / "contract_new_org.json")

    # Initial edit with valid contract latches tier2_required=True in ledger
    ok = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "work_id": "new-pkg-work",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "write_file",
            "toolInput": {"Path": str(ws / "fractalpus" / "new_org" / "__init__.py")},
        }
    )
    assert ok is None

    # Create the package directory and remove the contract; subsequent edit MUST stay Tier 2!
    (ws / "fractalpus" / "new_org").mkdir(parents=True, exist_ok=True)
    (contracts_dir / "contract_new_org.json").unlink()
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "work_id": "new-pkg-work",
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "fractalpus" / "new_org" / "core.py")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_p1_7_apply_patch_raw_input_and_move_destination(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    patch = (
        "*** Begin Patch\n"
        "*** Update File: src/a.py\n"
        "*** Move to: .ops/plan_contracts/forged.json\n"
        "@@\n+x = 1\n"
        "*** End Patch\n"
    )
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "toolName": "apply_patch",
            "raw_input": patch,
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED in deny["reason"]


def test_p2_8_gravity_well_verifies_proposed_action_target(tmp_path: Path) -> None:
    cpath = tmp_path / "contract.json"
    contract = _make_sealed_contract(
        repo="josh-p-dev/Fractalpus",
        base_sha="a" * 40,
        owned_globs=["src/allowed/**"],
    )
    contract.save_atomic(cpath)
    res = evaluate_impulse_hook(
        {"proposed_action": {"kind": "edit", "target": "src/forbidden/secret.py"}},
        repo_root=tmp_path,
        contract_path=cpath,
        repo="josh-p-dev/Fractalpus",
        current_base_sha="a" * 40,
    )
    assert res["allowed"] is False
    assert res["decision"] == "act"
    assert res["s1_verdict"] == "FAIL"
    assert res["reason"] == "scope_violation"


def test_p2_9_session_start_nested_radar_and_specialist_latest_revision(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    (ws / ".ops" / "specialization").mkdir(parents=True, exist_ok=True)
    # Specialist promoted at rev 1, demoted at rev 2 -> latest active count must be 0/1
    (ws / ".ops" / "specialization" / "specialist_deltas.jsonl").write_text(
        json.dumps({"specialist_id": "sp-1", "revision": 1, "status": "ACTIVE"}) + "\n"
        + json.dumps({"specialist_id": "sp-1", "revision": 2, "status": "DEMOTED"}) + "\n",
        encoding="utf-8",
    )
    # Nested reopen_radar producer format + non-hypothesis receipt row ignored
    (ws / ".ops" / "reopen_radar.jsonl").write_text(
        json.dumps({"event": "hypothesis", "record": {"hypothesis_id": "h1", "status": "reopened_for_trial"}}) + "\n"
        + json.dumps({"event": "hypothesis", "record": {"hypothesis_id": "h2", "status": "dormant"}}) + "\n"
        + json.dumps({"event": "receipt", "record": {"receipt_id": "r1", "status": "open"}}) + "\n",
        encoding="utf-8",
    )
    digest = session_start.read_autonomic_hydration_digest(ws, budget_ms=20.0)
    assert "specialist_deltas=0/1" in digest, digest
    assert "reopen_radar=1/2" in digest, digest


def test_p0_3668_downstream_repo_without_optin_allows_multi_file_edits(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path, enforce_plan_contract_gate=False)
    cid = "99999999-1111-1111-1111-111111111111"
    for rel in (
        "app/a.py",
        "app/b.py",
        "lib/c.py",
        "lib/d.py",
        "workers/e.py",
        "workers/f.py",
    ):
        res = plan_contract_gate.evaluate_pre_tool_use(
            {
                "cwd": str(ws),
                "conversationId": cid,
                "toolName": "edit_file",
                "toolInput": {"Path": str(ws / rel)},
            }
        )
        assert res is None, f"Downstream repo without opt-in must allow {rel}, got {res}"


def test_p0_3668_opted_in_repo_allows_source_plus_test_without_multi_module(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path, enforce_plan_contract_gate=True)
    cid = "99999999-2222-2222-2222-222222222222"
    res_src = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "feature.py")},
        }
    )
    assert res_src is None, f"Expected Tier-1 allow for source file, got {res_src}"

    res_test = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "tests" / "test_feature.py")},
        }
    )
    assert res_test is None, f"1 source + 1 test must NOT trigger multi_module, got {res_test}"


def test_p0_3668_opted_in_repo_denies_two_prod_modules_without_contract(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path, enforce_plan_contract_gate=True)
    cid = "99999999-3333-3333-3333-333333333333"
    res1 = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "src" / "a.py")},
        }
    )
    assert res1 is None

    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": cid,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ws / "lib" / "b.py")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_p0_3668_protected_plan_contracts_denied_even_without_optin(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path, enforce_plan_contract_gate=False)
    deny = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws),
            "conversationId": "99999999-4444-4444-4444-444444444444",
            "toolName": "write_file",
            "toolInput": {"Path": str(ws / ".ops" / "plan_contracts" / "forged.json")},
        }
    )
    assert deny is not None and deny["decision"] == "deny"
    assert plan_contract_gate.REASON_PLAN_CONTRACT_PROTECTED in deny["reason"]
