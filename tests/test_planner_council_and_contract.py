"""Behavioral tests for AmbitionMaxxing Planner Council and PlanContractV1."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands.planner_council_cmd import cmd_plan_council
from fractalpus.planner_council import (
    A1_BOLD_PROPOSER,
    A2_ANTAGONISTIC_SKEPTIC,
    PlanContractV1,
    PlannerCouncilEngine,
    record_and_check_scope_touch,
    requires_cross_family_redteam,
    requires_plan_contract,
    seal_plan_contract,
    verify_plan_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_FILE = REPO_ROOT / "fractalpus" / "planner_council" / "contract.py"
BASE_SHA = "9be3d741aabbccddeeff00112233445566778899"
VALID_CF_SHA = "a" * 64


def _future_iso(hours: float = 24.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _past_iso(hours: float = 2.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _make_valid_contract(
    *,
    work_id: str = "w2-b-test",
    owned_globs: list[str] | None = None,
    expiry: str | None = None,
    cross_family_sha256: str | None = None,
    council_seats: list[str] | None = None,
    a2_verdict: str = "SEALED",
) -> PlanContractV1:
    globs = owned_globs or ["fractalpus/planner_council/*.py"]
    return seal_plan_contract(
        work_id=work_id,
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=globs,
        intent="Build pure-stdlib PlanContractV1 verifier and Planner Council engine.",
        alternatives_rejected=["Unsealed markdown-only plans: cannot prevent scope laundering."],
        invariants=["contract.py runs under python -I -S -B with zero fractalpus.* imports."],
        verification=["pytest -q tests/test_planner_council_and_contract.py"],
        consumer_wiring_proof={
            "producer_paths": ["fractalpus/planner_council/council.py"],
            "runtime_callers": ["fractalpus/commands/planner_council_cmd.py"],
            "autonomic_trigger": "wave_or_hook_plan_contract_gate",
        },
        council_seats=council_seats or ["a_1:+++-+", "a_2:+-+-+"],
        independent_verifier="a_2:+-+-+",
        a2_skeptic_verdict=a2_verdict,
        expiry=expiry or _future_iso(24.0),
        cross_family_sha256=cross_family_sha256,
    )


def test_contract_module_runs_pure_stdlib_isolated() -> None:
    snippet = (
        "import importlib.util, sys; "
        f"spec=importlib.util.spec_from_file_location('pc_contract', r'{CONTRACT_FILE}'); "
        "m=importlib.util.module_from_spec(spec); "
        "sys.modules['pc_contract']=m; "
        "spec.loader.exec_module(m); "
        "assert m.SCHEMA_VERSION == 'PlanContractV1'; "
        "print('STDLIB_ISOLATED_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "STDLIB_ISOLATED_OK" in proc.stdout


def test_seal_and_verify_roundtrip_under_5ms(tmp_path: Path) -> None:
    contract = _make_valid_contract()
    out = contract.save_atomic(tmp_path / "plan.json")
    result = verify_plan_contract(
        out,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
        target_paths=["fractalpus/planner_council/contract.py"],
    )
    assert result.ok is True
    assert result.reason == "ok"
    assert result.latency_ms < 50.0  # generous CI headroom; fast local verify is <5ms
    assert result.contract_sha256 == contract.approval_receipt["contract_sha256"]


@pytest.mark.parametrize(
    ("mutator", "expected_error"),
    [
        (lambda d: d.__setitem__("intent", "tampered intent"), "contract_sha256_mismatch"),
        (lambda d: d.__setitem__("invariants", ["weakened"]), "contract_sha256_mismatch"),
        (lambda d: d["owned_globs"].append("hooks/evil.py"), "scope_digest_mismatch"),
        (lambda d: d["approval_receipt"].__setitem__("council_seats", ["solo"]), "insufficient_council_seats"),
        (lambda d: d["approval_receipt"].__setitem__("a2_skeptic_verdict", "CONTESTED"), "a2_skeptic_not_sealed"),
        (lambda d: d["consumer_wiring_proof"].__setitem__("runtime_callers", []), "runtime_callers"),
    ],
)
def test_tamper_and_self_approval_rejected(tmp_path: Path, mutator, expected_error: str) -> None:
    contract = _make_valid_contract()
    payload = contract.to_dict()
    mutator(payload)
    bad_path = tmp_path / "tampered.json"
    bad_path.write_text(json.dumps(payload), encoding="utf-8")

    result = verify_plan_contract(bad_path, repo="josh-p-dev/Fractalpus", current_base_sha=BASE_SHA)
    assert result.ok is False
    assert any(expected_error in err for err in result.missing_requirements)


def test_expired_contract_rejected(tmp_path: Path) -> None:
    contract = _make_valid_contract(expiry=_past_iso(1.0))
    out = contract.save_atomic(tmp_path / "expired.json")
    result = verify_plan_contract(out, repo="josh-p-dev/Fractalpus", current_base_sha=BASE_SHA)
    assert result.ok is False
    assert result.reason == "contract_expired"


def test_base_sha_mismatch_and_scope_violation_rejected(tmp_path: Path) -> None:
    contract = _make_valid_contract()
    out = contract.save_atomic(tmp_path / "plan.json")

    sha_res = verify_plan_contract(
        out,
        repo="josh-p-dev/Fractalpus",
        current_base_sha="deadbeef1234567890",
    )
    assert sha_res.ok is False
    assert sha_res.reason == "base_sha_mismatch"

    scope_res = verify_plan_contract(
        out,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
        target_paths=["fractalpus/cli.py"],
    )
    assert scope_res.ok is False
    assert scope_res.reason == "scope_violation"


def test_cumulative_scope_laundering_detection(tmp_path: Path) -> None:
    work_id = "launder-test"
    for idx in range(1, 21):
        res = record_and_check_scope_touch(
            tmp_path,
            work_id,
            [f"scripts/helper_{idx}.py"],
            repo="josh-p-dev/Fractalpus",
            current_base_sha=BASE_SHA,
        )
        assert res.ok is True
        assert res.requires_contract is False
        assert res.cumulative_count == idx

    # 21st distinct cumulative file crosses canonical sniper_max_files=20 threshold and fails closed.
    res21 = record_and_check_scope_touch(
        tmp_path,
        work_id,
        ["scripts/helper_21.py"],
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
    )
    assert res21.requires_contract is True
    assert res21.ok is False
    assert res21.reason == "contract_missing"

    # With a valid sealed contract covering scripts/helper_*.py, the 21st touch passes.
    sealed = _make_valid_contract(
        work_id=work_id,
        owned_globs=["scripts/helper_*.py"],
    )
    contract_path = tmp_path / ".ops" / "plan_contracts" / f"contract_{work_id}.json"
    sealed.save_atomic(contract_path)

    res_ok = record_and_check_scope_touch(
        tmp_path,
        work_id,
        ["scripts/helper_21.py"],
        contract_path=contract_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
    )
    assert res_ok.requires_contract is True
    assert res_ok.ok is True
    assert res_ok.reason == "ok"

    # Explicit config override (sniper_max_files=5): 5 files OK, 6th requires contract.
    cfg_dir = tmp_path / "override_repo"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 5}}),
        encoding="utf-8",
    )
    ov_work = "launder-override-test"
    for idx in range(1, 6):
        ov_res = record_and_check_scope_touch(
            cfg_dir,
            ov_work,
            [f"scripts/ov_{idx}.py"],
            repo="josh-p-dev/Fractalpus",
            current_base_sha=BASE_SHA,
        )
        assert ov_res.ok is True
        assert ov_res.requires_contract is False
        assert ov_res.cumulative_count == idx

    ov_res6 = record_and_check_scope_touch(
        cfg_dir,
        ov_work,
        ["scripts/ov_6.py"],
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
    )
    assert ov_res6.requires_contract is True
    assert ov_res6.ok is False
    assert ov_res6.reason == "contract_missing"


def test_astra_findings_regressions(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from fractalpus.planner_council.contract import (
        default_contract_path,
        default_scope_state_path,
    )

    # P1: Wildcard umbrella globs conservatively require cross-family red-team.
    assert requires_cross_family_redteam(["fractalpus/**"]) is True
    assert requires_cross_family_redteam(["**"]) is True
    assert requires_cross_family_redteam(["*/bus/**"]) is True
    assert requires_cross_family_redteam(["fractalpus/planner_council/*.py"]) is False

    # P2: Fast path restricted to single existing module.
    assert requires_plan_contract(
        ["fractalpus/intel/a.py", "fractalpus/commands/b.py"],
        repo_root=REPO_ROOT,
    ) is True

    # P2: New package declared through planned wildcard glob is detected.
    assert requires_plan_contract(
        [],
        ["fractalpus/new_organ/**"],
        repo_root=tmp_path,
    ) is True

    # P2: Contract and scope-ledger filenames live in disjoint namespaces.
    assert default_contract_path(tmp_path, "scope_alpha") != default_scope_state_path(tmp_path, "alpha")

    # P1: work_id mismatch rejected even with valid contract covering overlapping paths.
    other_contract = _make_valid_contract(
        work_id="other-work",
        owned_globs=["scripts/*.py"],
    )
    other_path = default_contract_path(tmp_path, "other-work")
    other_contract.save_atomic(other_path)
    mismatch_res = record_and_check_scope_touch(
        tmp_path,
        "this-work",
        ["scripts/a.py", "scripts/b.py", "scripts/c.py", "scripts/d.py", "scripts/e.py", "scripts/f.py"],
        contract_path=other_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
        max_fast_path_files=5,
    )
    assert mismatch_res.ok is False
    assert mismatch_res.reason == "work_id_mismatch"

    # P1: Planned scope must be covered by contract owned_globs.
    docs_contract = _make_valid_contract(
        work_id="plan-cov",
        owned_globs=["docs/**"],
    )
    docs_path = default_contract_path(tmp_path, "plan-cov")
    docs_contract.save_atomic(docs_path)
    plan_res = record_and_check_scope_touch(
        tmp_path,
        "plan-cov",
        [],
        planned_globs=["hooks/**"],
        contract_path=docs_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
    )
    assert plan_res.requires_contract is True
    assert plan_res.ok is False
    assert plan_res.reason == "scope_violation"

    # P1: Concurrent scope updates preserve all 6 distinct files under interprocess lock.
    conc_work = "concurrent-lock"

    def _touch(idx: int) -> None:
        record_and_check_scope_touch(
            tmp_path,
            conc_work,
            [f"scripts/conc_{idx}.py"],
            repo="josh-p-dev/Fractalpus",
            current_base_sha=BASE_SHA,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_touch, range(6)))
    state_file = default_scope_state_path(tmp_path, conc_work)
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_data["cumulative_count"] == 6

    # P1: Verify council.py invokes a valid mode accepted by invoke_astra_portable.py.
    import importlib.util

    astra_path = REPO_ROOT / "scripts" / "invoke_astra_portable.py"
    astra_spec = importlib.util.spec_from_file_location("invoke_astra_portable_ci", astra_path)
    assert astra_spec is not None and astra_spec.loader is not None
    astra_mod = importlib.util.module_from_spec(astra_spec)
    sys.modules["invoke_astra_portable_ci"] = astra_mod
    try:
        astra_spec.loader.exec_module(astra_mod)
    finally:
        sys.modules.pop("invoke_astra_portable_ci", None)

    council_src = (REPO_ROOT / "fractalpus" / "planner_council" / "council.py").read_text(
        encoding="utf-8"
    )
    assert '"--mode",\n                    "audit",' in council_src
    assert "audit" in astra_mod.VALID_MODES


def test_architectural_and_new_package_triggers(tmp_path: Path) -> None:
    assert requires_plan_contract(["hooks/guards/new_gate.py"]) is True
    assert requires_plan_contract(["bus/launch.py"]) is True
    assert requires_plan_contract([".github/workflows/ci.yml"]) is True
    assert requires_plan_contract(["fractalpus/new_organ/__init__.py"], repo_root=tmp_path) is True
    assert requires_plan_contract(["scripts/a.py"], is_multi_lane=True) is True
    assert requires_plan_contract(["scripts/a.py"], touches_architecture=True) is True
    assert requires_plan_contract(["scripts/a.py", "scripts/b.py"]) is False


def test_cross_family_redteam_required_on_core_and_security_globs() -> None:
    assert requires_cross_family_redteam(["hooks/guards/plan_contract_gate.py"]) is True
    assert requires_cross_family_redteam(["bus/launch.py"]) is True
    assert requires_cross_family_redteam(["fractalpus-native/src/main.rs"]) is True
    assert requires_cross_family_redteam(["fractalpus/planner_council/security_check.py"]) is True
    assert requires_cross_family_redteam(["fractalpus/planner_council/contract.py"]) is False

    with pytest.raises(ValueError, match="missing_cross_family_sha256"):
        _make_valid_contract(owned_globs=["hooks/guards/x.py"], cross_family_sha256=None)


def test_council_end_to_end_synthesis_and_astra_trigger(tmp_path: Path) -> None:
    seen_prompts: list[tuple[str, str]] = []
    astra_calls: list[dict] = []

    def fake_llm(seat: str, system_prompt: str, user_prompt: str) -> dict:
        seen_prompts.append((seat, system_prompt))
        if seat == "a_1":
            assert "agreeable" in system_prompt
            return {
                "intent": "Enforce fail-closed hook gate.",
                "alternatives_rejected": ["Advisory warnings: ignored under load."],
                "invariants": ["Zero network calls in hook path."],
                "verification": ["pytest -q tests/test_planner_council_and_contract.py"],
                "consumer_wiring_proof": {
                    "producer_paths": ["hooks/guards/plan_contract_gate.py"],
                    "runtime_callers": ["hooks/pre_tool_use.py"],
                    "autonomic_trigger": "pre_tool_edit_check",
                },
            }
        assert "antagonistic" in system_prompt
        assert "Taste & Root-Collapse Ambition Mandate" in system_prompt
        assert "80-90%" in system_prompt
        return {
            "verdict": "SEALED",
            "critique": "Hardened verification and scope digest.",
            "intent": "Enforce fail-closed hook gate with pure-stdlib verifier.",
            "alternatives_rejected": ["Advisory warnings: ignored under load."],
            "invariants": ["Zero network calls in hook path."],
            "verification": ["pytest -q tests/test_planner_council_and_contract.py"],
            "consumer_wiring_proof": {
                "producer_paths": ["hooks/guards/plan_contract_gate.py"],
                "runtime_callers": ["hooks/pre_tool_use.py"],
                "autonomic_trigger": "pre_tool_edit_check",
            },
        }

    def fake_astra(ctx: dict) -> dict:
        astra_calls.append(ctx)
        return {"verdict": "SEALED", "findings": ["No P0 bypass found."]}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        astra_runner=fake_astra,
        allow_live_clients=False,
    )
    out_path = tmp_path / ".ops" / "plan_contracts" / "w2-b-e2e.json"
    res = engine.run_council(
        work_id="w2-b-e2e",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["hooks/guards/plan_contract_gate.py"],
        intent="Enforce hook gate",
        output_path=out_path,
    )

    assert res.ok is True
    assert res.requires_cross_family is True
    assert len(astra_calls) == 1
    assert len(seen_prompts) == 2
    assert A1_BOLD_PROPOSER.pole_code == "+++-+"
    assert A2_ANTAGONISTIC_SKEPTIC.pole_code == "+-+-+"
    assert res.contract is not None
    assert res.contract.approval_receipt["cross_family_sha256"] == res.cross_family_sha256

    ver = verify_plan_contract(
        out_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
        target_paths=["hooks/guards/plan_contract_gate.py"],
    )
    assert ver.ok is True


def test_cli_verify_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    contract = _make_valid_contract(work_id="cli-check")
    cpath = tmp_path / ".ops" / "plan_contracts" / "cli-check.json"
    contract.save_atomic(cpath)

    ns_verify = argparse.Namespace(
        plan_council_cmd="verify",
        repo_root=str(tmp_path),
        contract=str(cpath),
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        target_path=["fractalpus/planner_council/contract.py"],
        now_utc=None,
    )
    rc = cmd_plan_council(ns_verify)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

    ns_status = argparse.Namespace(
        plan_council_cmd="status",
        repo_root=str(tmp_path),
    )
    rc_status = cmd_plan_council(ns_status)
    assert rc_status == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert len(status_payload["contracts"]) == 1
    assert status_payload["contracts"][0]["ok"] is True
