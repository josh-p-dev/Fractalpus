"""Behavioral red-team falsification tests for the Proof-Carrying SmartScript Compiler
and its patch_tournament consumer wiring.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

import pytest

import fractalpus.frontier as frontier
from fractalpus.frontier import patch_tournament
from fractalpus.frontier.patch_tournament import (
    PatchCandidate,
    TournamentSpec,
    load_tournament_spec,
    run_patch_tournament,
    verify_candidate_pcc_proof,
    verify_tournament_receipt,
)
from fractalpus.frontier.proof_carrying_smartscript import (
    CHECKER_VERSION,
    S0_CONTRACT_IR_SCHEMA,
    SCHEMA_VERSION as PCC_SCHEMA_VERSION,
    EffectAuditResult,
    ProofBindingV1,
    ProofCarryingSmartScriptV1,
    ProofVerificationResult,
    S0ContractIR,
    audit_effect_signature,
    build_s0_contract_ir,
    canonicalize_python_ast,
    compile_proof_carrying_smartscript,
    compute_proof_binding,
    export_blood_s0_skeleton,
    normalize_source,
    verify_proof_envelope,
)

CLEAN_SOURCE = '''"""Pure integer accumulator smartscript."""


def clamp_add(a: int, b: int, limit: int = 100) -> int:
    total = a + b
    if total > limit:
        return limit
    if total < -limit:
        return -limit
    return total
'''

CLEAN_SPEC: dict[str, Any] = {
    "contract": "clamp_add returns a + b clamped to [-limit, limit]",
    "domain": "int",
    "monotone": True,
}

CLEAN_PRE = ("isinstance(a, int)", "isinstance(b, int)", "limit >= 0")
CLEAN_POST = ("-limit <= result <= limit",)
CLEAN_BOUNDS: dict[str, Any] = {"max_cpu_ms": 50, "max_memory_mb": 16}

TEST_KEY_PRIMARY = "unit-test-hmac-alpha"
TEST_KEY_WRONG = "unit-test-hmac-beta"

ALL_13_BINDING_FIELDS = (
    "canonical_ast_sha256",
    "normalized_source_sha256",
    "lineage",
    "assumptions",
    "checker_version",
    "resource_bounds",
    "spec_digest",
    "effect_signature",
    "mutation_parent",
    "canonical_ir_sha256",
    "seed",
    "trials",
    "shrink_receipt_sha256",
)


@dataclass(frozen=True)
class SyntheticAchWitness:
    seed: int
    trials: int
    shrink_receipt: dict[str, Any]
    counterexamples: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "trials": self.trials,
            "shrink_receipt": dict(self.shrink_receipt),
            "counterexamples": list(self.counterexamples),
        }


def _compile_clean(
    *,
    source: str = CLEAN_SOURCE,
    ach_witness: Any = None,
    effect_signature: tuple[str, ...] = (),
    hmac_key: str | None = TEST_KEY_PRIMARY,
) -> ProofCarryingSmartScriptV1:
    if ach_witness is None:
        ach_witness = {
            "seed": 17,
            "trials": 40,
            "shrink_receipt": {"shrunk_steps": 0, "status": "pass"},
        }
    return compile_proof_carrying_smartscript(
        "clamp_add_v1",
        source,
        spec=CLEAN_SPEC,
        ux_invariants=("deterministic", "bounded_output"),
        ach_witness=ach_witness,
        pre_assertions=CLEAN_PRE,
        post_assertions=CLEAN_POST,
        lineage="f3-pcc-test-lineage",
        assumptions=("pure_python_3_10_plus",),
        checker_version=CHECKER_VERSION,
        resource_bounds=CLEAN_BOUNDS,
        effect_signature=effect_signature,
        mutation_parent="parent-000",
        seed=17,
        trials=40,
        shrink_receipt={"shrunk_steps": 0, "status": "pass"},
        include_blood_skeleton=True,
        hmac_key=hmac_key,
    )


def _tamper_value(field_name: str, original: Any) -> Any:
    if field_name in {
        "canonical_ast_sha256",
        "normalized_source_sha256",
        "spec_digest",
        "canonical_ir_sha256",
        "shrink_receipt_sha256",
    }:
        assert isinstance(original, str) and len(original) == 64
        return ("0" if original[0] != "0" else "1") + original[1:]
    if field_name in {"lineage", "checker_version", "mutation_parent"}:
        return f"{original}-tampered"
    if field_name in {"assumptions", "effect_signature"}:
        return list(original) + ["tampered_entry"]
    if field_name == "resource_bounds":
        mutated = dict(original)
        mutated["max_cpu_ms"] = int(mutated.get("max_cpu_ms", 0)) + 1
        return mutated
    if field_name in {"seed", "trials"}:
        return int(original) + 1
    raise AssertionError(f"Unhandled binding field: {field_name}")


# ---------------------------------------------------------------------------
# Suite 1: Strict Content-Address Binding & Zero-TOCTOU (ALL 13 fields + HMAC + IR/Blood drift)
# ---------------------------------------------------------------------------


def test_compile_and_verify_clean_mapping_and_dataclass_witness() -> None:
    env_map = _compile_clean()
    assert isinstance(env_map, ProofCarryingSmartScriptV1)
    assert env_map.schema_version == PCC_SCHEMA_VERSION
    assert env_map.s0_contract_ir.schema_version == S0_CONTRACT_IR_SCHEMA
    assert env_map.blood_s0_skeleton is not None

    res_map = verify_proof_envelope(env_map, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert isinstance(res_map, ProofVerificationResult)
    assert res_map.valid is True
    assert res_map.no_cache is True
    assert res_map.binding_hash_match is True
    assert res_map.hmac_valid is True
    assert res_map.ir_zero_drift_valid is True
    assert res_map.effect_audit.passed is True
    assert tuple(res_map.violations) == ()

    witness_obj = SyntheticAchWitness(
        seed=99,
        trials=64,
        shrink_receipt={"shrunk_steps": 2, "status": "minimal"},
        counterexamples=(),
    )
    env_dc = compile_proof_carrying_smartscript(
        "clamp_add_dc",
        CLEAN_SOURCE,
        spec=CLEAN_SPEC,
        ux_invariants=("deterministic",),
        ach_witness=witness_obj,
        pre_assertions=CLEAN_PRE,
        post_assertions=CLEAN_POST,
        resource_bounds=CLEAN_BOUNDS,
        effect_signature=(),
        hmac_key=TEST_KEY_PRIMARY,
    )
    res_dc = verify_proof_envelope(env_dc, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_dc.valid is True
    assert res_dc.binding_hash_match is True
    assert res_dc.hmac_valid is True
    assert res_dc.ir_zero_drift_valid is True
    assert tuple(res_dc.violations) == ()


def test_serialization_roundtrip_preserves_verification() -> None:
    env = _compile_clean()
    raw = env.to_dict()
    rehydrated = ProofCarryingSmartScriptV1.from_dict(copy.deepcopy(raw))
    res_obj = verify_proof_envelope(rehydrated, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    res_raw = verify_proof_envelope(raw, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_obj.valid is True
    assert res_raw.valid is True
    assert res_obj.verified_binding_hash == env.binding.binding_hash
    assert res_raw.verified_binding_hash == env.binding.binding_hash


@pytest.mark.parametrize("field_name", ALL_13_BINDING_FIELDS)
def test_mutating_each_of_13_binding_fields_fails_closed(field_name: str) -> None:
    env = _compile_clean()
    tampered = env.to_dict()
    assert field_name in tampered["binding"], f"Missing binding field: {field_name}"
    tampered["binding"][field_name] = _tamper_value(field_name, tampered["binding"][field_name])

    res = verify_proof_envelope(tampered, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res.valid is False, f"Tampering {field_name} MUST fail closed"
    assert len(res.violations) >= 1


def test_hmac_tamper_and_wrong_key_fail_closed() -> None:
    env = _compile_clean(hmac_key=TEST_KEY_PRIMARY)

    tampered = env.to_dict()
    orig_hmac = tampered["binding"]["witness_hmac_sha256"]
    tampered["binding"]["witness_hmac_sha256"] = ("f" if orig_hmac[0] != "f" else "a") + orig_hmac[1:]

    res_bad_hmac = verify_proof_envelope(tampered, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_bad_hmac.valid is False
    assert res_bad_hmac.hmac_valid is False

    res_wrong_key = verify_proof_envelope(env, no_cache=True, hmac_key=TEST_KEY_WRONG)
    assert res_wrong_key.valid is False
    assert res_wrong_key.hmac_valid is False


def test_wrong_expected_checker_version_fails_closed() -> None:
    env = _compile_clean()
    res = verify_proof_envelope(
        env,
        no_cache=True,
        expected_checker_version="pcc-verifier.9.9.9",
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert res.valid is False
    assert len(res.violations) >= 1


def test_mutated_s0_contract_ir_and_blood_skeleton_fail_closed() -> None:
    env = _compile_clean()

    tampered_ir = env.to_dict()
    tampered_ir["s0_contract_ir"]["post_assertions"] = list(CLEAN_POST) + ["result != 42"]
    res_ir = verify_proof_envelope(tampered_ir, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_ir.valid is False
    assert res_ir.ir_zero_drift_valid is False

    tampered_ir_sha = env.to_dict()
    orig_sha = tampered_ir_sha["s0_contract_ir"]["canonical_ir_sha256"]
    tampered_ir_sha["s0_contract_ir"]["canonical_ir_sha256"] = (
        ("0" if orig_sha[0] != "0" else "1") + orig_sha[1:]
    )
    res_ir_sha = verify_proof_envelope(tampered_ir_sha, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_ir_sha.valid is False
    assert res_ir_sha.ir_zero_drift_valid is False

    tampered_blood = env.to_dict()
    tampered_blood["blood_s0_skeleton"] = str(tampered_blood["blood_s0_skeleton"]) + "\n// drifted"
    res_blood = verify_proof_envelope(tampered_blood, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_blood.valid is False
    assert res_blood.ir_zero_drift_valid is False


def test_mutated_spec_or_source_fails_closed() -> None:
    env = _compile_clean()

    tampered_spec = env.to_dict()
    tampered_spec["spec"]["contract"] = "tampered contract"
    res_spec = verify_proof_envelope(tampered_spec, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_spec.valid is False

    tampered_src = env.to_dict()
    tampered_src["source"] = CLEAN_SOURCE.replace("return total", "return total + 1")
    res_src = verify_proof_envelope(tampered_src, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res_src.valid is False


# ---------------------------------------------------------------------------
# Suite 2: Disk TOCTOU Test (tmp_path)
# ---------------------------------------------------------------------------


def test_disk_toctou_detects_single_byte_mutation(tmp_path: Path) -> None:
    script_path = tmp_path / "script.py"
    script_path.write_text(CLEAN_SOURCE, encoding="utf-8", newline="\n")

    env = _compile_clean(source=script_path.read_text(encoding="utf-8"))
    ok_res = verify_proof_envelope(
        env,
        target_source=script_path,
        no_cache=True,
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert ok_res.valid is True
    assert ok_res.binding_hash_match is True

    # 1-byte comment/whitespace edit on disk
    script_path.write_text(CLEAN_SOURCE + " ", encoding="utf-8", newline="\n")
    bad_ws = verify_proof_envelope(
        env,
        target_source=script_path,
        no_cache=True,
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert bad_ws.valid is False

    # 1-byte literal edit on disk
    script_path.write_text(CLEAN_SOURCE.replace("100", "101"), encoding="utf-8", newline="\n")
    bad_lit = verify_proof_envelope(
        env,
        target_source=script_path,
        no_cache=True,
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert bad_lit.valid is False


def test_normalize_source_line_endings() -> None:
    lf = "def f():\n    return 1\n"
    crlf = "def f():\r\n    return 1\r\n"
    cr = "def f():\r    return 1\r"
    assert normalize_source(crlf) == lf
    assert normalize_source(cr) == lf
    assert normalize_source(lf) == lf

    env = _compile_clean(source=lf)
    res_crlf = verify_proof_envelope(
        env,
        target_source=lf.replace("\n", "\r\n"),
        no_cache=True,
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert res_crlf.valid is True


# ---------------------------------------------------------------------------
# Suite 3: Effect-Escape Fail-Closed (direct + aliased)
# ---------------------------------------------------------------------------

ESCAPE_CASES: list[tuple[str, str, str]] = [
    ("subprocess_direct", 'import subprocess\nsubprocess.run(["echo", "hi"])\n', "subprocess"),
    ("subprocess_alias", 'import subprocess as sp\nsp.run(["echo", "hi"])\n', "subprocess"),
    ("os_system_direct", 'import os\nos.system("echo hi")\n', "subprocess"),
    ("os_system_alias", 'from os import system as run_cmd\nrun_cmd("echo hi")\n', "subprocess"),
    ("os_getattr_system", 'import os\ngetattr(os, "system")("echo hi")\n', "subprocess"),
    ("urllib_urlopen", 'import urllib.request\nurllib.request.urlopen("https://example.com")\n', "network"),
    ("socket_import", "import socket\n", "network"),
    ("open_write", 'open("x.txt", "w").write("hi")\n', "fs_write"),
    ("pathlib_write_text", 'from pathlib import Path\nPath("x.txt").write_text("hi")\n', "fs_write"),
    ("pathlib_getattr_write_text", 'from pathlib import Path\ngetattr(Path("x"), "write_text")("y")\n', "fs_write"),
    ("open_read", 'open("x.txt").read()\n', "fs_read"),
    ("eval_call", 'eval("1+1")\n', "dynamic_exec"),
    ("exec_call", 'exec("x=1")\n', "dynamic_exec"),
    ("importlib_alias", 'from importlib import import_module as im\nim("json")\n', "dynamic_exec"),
]


@pytest.mark.parametrize("case_id,snippet,expected_effect", ESCAPE_CASES)
def test_effect_escape_fails_closed_when_undeclared(
    case_id: str,
    snippet: str,
    expected_effect: str,
) -> None:
    audit = audit_effect_signature(snippet, declared_effects=())
    assert isinstance(audit, EffectAuditResult)
    assert audit.passed is False, f"{case_id} should fail closed when undeclared"
    assert expected_effect in audit.detected_effects, f"{case_id} missed {expected_effect}: {audit}"
    assert audit.undeclared_escapes

    with pytest.raises(ValueError):
        compile_proof_carrying_smartscript(
            f"escape_{case_id}",
            snippet,
            spec=CLEAN_SPEC,
            effect_signature=(),
            hmac_key=TEST_KEY_PRIMARY,
        )


@pytest.mark.parametrize("case_id,snippet,expected_effect", ESCAPE_CASES)
def test_effect_escape_passes_when_explicitly_declared(
    case_id: str,
    snippet: str,
    expected_effect: str,
) -> None:
    audit = audit_effect_signature(snippet, declared_effects=(expected_effect,))
    assert audit.passed is True, f"{case_id} failed despite declaring {expected_effect}: {audit}"
    assert tuple(audit.undeclared_escapes) == ()

    env = compile_proof_carrying_smartscript(
        f"declared_{case_id}",
        snippet,
        spec=CLEAN_SPEC,
        effect_signature=(expected_effect,),
        hmac_key=TEST_KEY_PRIMARY,
    )
    res = verify_proof_envelope(env, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res.valid is True
    assert res.effect_audit.passed is True


def test_effect_audit_syntax_error_fails_closed() -> None:
    audit = audit_effect_signature("def broken(:\n    pass\n")
    assert audit.passed is False
    assert audit.undeclared_escapes


def test_effect_audit_plain_os_import_without_subprocess_call() -> None:
    audit = audit_effect_signature("import os\nX = os.sep\n", declared_effects=())
    assert "subprocess" not in audit.detected_effects
    assert audit.passed is True


def test_injecting_undeclared_effect_into_verified_envelope_fails_closed() -> None:
    env = _compile_clean()
    tampered = env.to_dict()
    injected = CLEAN_SOURCE + '\nimport subprocess as sp\nsp.run(["echo", "escape"])\n'
    tampered["source"] = injected
    tampered["binding"]["canonical_ast_sha256"] = hashlib.sha256(
        canonicalize_python_ast(injected).encode("utf-8")
    ).hexdigest()
    tampered["binding"]["normalized_source_sha256"] = hashlib.sha256(
        normalize_source(injected).encode("utf-8")
    ).hexdigest()

    res = verify_proof_envelope(tampered, no_cache=True, hmac_key=TEST_KEY_PRIMARY)
    assert res.valid is False
    assert res.effect_audit.passed is False
    assert "subprocess" in res.effect_audit.detected_effects


# ---------------------------------------------------------------------------
# Suite 4: Zero-Drift Python S0 <-> Blood S0 IR Conformance
# ---------------------------------------------------------------------------


def test_s0_contract_ir_canonical_json_and_blood_skeleton_conformance() -> None:
    ir = build_s0_contract_ir(
        "zero_drift_demo",
        pre_assertions=("x >= 0", "y > 0"),
        post_assertions=("result >= 0",),
        resource_bounds={"max_memory_mb": 32, "max_cpu_ms": 20},
        effect_signature=("fs_read",),
    )
    assert isinstance(ir, S0ContractIR)

    canonical_json = ir.to_canonical_json()
    parsed = json.loads(canonical_json)
    reserialized = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert canonical_json == reserialized

    expected_sha = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    assert ir.canonical_ir_sha256 == expected_sha

    skeleton = export_blood_s0_skeleton(ir)
    assert skeleton == ir.export_blood_s0_skeleton()
    assert ir.canonical_ir_sha256 in skeleton
    assert ir.script_id in skeleton
    for pre in ir.pre_assertions:
        assert pre in skeleton
    for post in ir.post_assertions:
        assert post in skeleton
    assert "max_cpu_ms" in skeleton
    assert "max_memory_mb" in skeleton
    assert "fs_read" in skeleton


def test_compute_proof_binding_deterministic() -> None:
    ir = build_s0_contract_ir("det_script", pre_assertions=("True",), post_assertions=("True",))
    b1 = compute_proof_binding(
        source=CLEAN_SOURCE,
        spec=CLEAN_SPEC,
        canonical_ir_sha256=ir.canonical_ir_sha256,
        lineage="lin",
        assumptions=("a",),
        checker_version=CHECKER_VERSION,
        resource_bounds=CLEAN_BOUNDS,
        effect_signature=(),
        mutation_parent="none",
        seed=42,
        trials=25,
        shrink_receipt={"status": "ok"},
        hmac_key=TEST_KEY_PRIMARY,
    )
    b2 = compute_proof_binding(
        source=CLEAN_SOURCE,
        spec=CLEAN_SPEC,
        canonical_ir_sha256=ir.canonical_ir_sha256,
        lineage="lin",
        assumptions=("a",),
        checker_version=CHECKER_VERSION,
        resource_bounds=CLEAN_BOUNDS,
        effect_signature=(),
        mutation_parent="none",
        seed=42,
        trials=25,
        shrink_receipt={"status": "ok"},
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert isinstance(b1, ProofBindingV1)
    assert b1.to_dict() == b2.to_dict()


# ---------------------------------------------------------------------------
# Suite 5: Real Consumer Wiring in patch_tournament.py
# ---------------------------------------------------------------------------


def _make_tournament_project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "smart.py").write_text(CLEAN_SOURCE, encoding="utf-8", newline="\n")
    (proj / "test_smart.py").write_text(
        "import unittest\n"
        "from smart import clamp_add\n"
        "class T(unittest.TestCase):\n"
        "    def test_clamp(self):\n"
        "        self.assertEqual(clamp_add(60, 60, 100), 100)\n"
        "        self.assertEqual(clamp_add(3, 4, 100), 7)\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
        newline="\n",
    )
    return proj


def test_patch_tournament_pcc_gate_accepts_valid_and_disqualifies_tampered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _make_tournament_project(tmp_path)
    valid_env = _compile_clean(hmac_key=None)
    tampered_env = valid_env.to_dict()
    tampered_env["binding"]["seed"] = int(tampered_env["binding"]["seed"]) + 1

    captured_calls: list[dict[str, Any]] = []
    import fractalpus.octopus_ledger.emitter as emitter_mod

    def _capture_activation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append({"args": args, "kwargs": kwargs})
        return {}

    monkeypatch.setattr(emitter_mod, "record_organ_activation", _capture_activation)

    cand_valid = PatchCandidate(
        candidate_id="cand_valid",
        label="Valid PCC Candidate",
        file_updates={"smart.py": CLEAN_SOURCE},
        pcc_envelope=valid_env,
    )
    cand_bad = PatchCandidate(
        candidate_id="cand_bad",
        label="Tampered PCC Candidate",
        file_updates={"smart.py": CLEAN_SOURCE},
        pcc_envelope=tampered_env,
    )

    spec = TournamentSpec(
        tournament_id="pcc_wiring_test",
        source_dir=str(proj),
        candidates=(cand_valid, cand_bad),
        test_command=(sys.executable, "-S", "-m", "unittest", "test_smart.py"),
        timeout_seconds=30.0,
    )
    receipt = run_patch_tournament(spec)
    ok_receipt, errs = verify_tournament_receipt(receipt)
    assert ok_receipt is True, errs
    assert receipt.winner_id == "cand_valid"
    assert receipt.all_failed is False

    evals = {ev.candidate_id: ev for ev in receipt.evaluations}
    assert evals["cand_valid"].eligible is True
    assert evals["cand_valid"].gate_outcome.pcc_ok is True
    assert evals["cand_bad"].eligible is False
    assert evals["cand_bad"].gate_outcome.pcc_ok is False
    assert "pcc_proof_invalid" in evals["cand_bad"].gate_outcome.disqualification_reasons
    assert receipt.pairwise_matrix["cand_valid"]["cand_bad"] == "win"
    assert receipt.pairwise_matrix["cand_bad"]["cand_valid"] == "loss"

    pcc_calls = [
        c
        for c in captured_calls
        if c["kwargs"].get("organ_id") == "proof_carrying_smartscript"
        and c["kwargs"].get("phase") == "patch_tournament_pcc_gate"
    ]
    assert len(pcc_calls) == 1
    kw = pcc_calls[0]["kwargs"]
    assert kw["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert kw["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert "behavioral_delta" in kw["decision_effect"]

    # Helper function direct check
    assert verify_candidate_pcc_proof(cand_valid).valid is True
    assert verify_candidate_pcc_proof(cand_bad).valid is False


def test_patch_tournament_require_pcc_proof_disqualifies_missing_envelope(tmp_path: Path) -> None:
    proj = _make_tournament_project(tmp_path)
    cand_missing = PatchCandidate(
        candidate_id="cand_missing",
        label="No PCC Envelope",
        file_updates={"smart.py": CLEAN_SOURCE},
        pcc_envelope=None,
    )
    assert verify_candidate_pcc_proof(cand_missing) is None

    spec = TournamentSpec(
        tournament_id="pcc_required_test",
        source_dir=str(proj),
        candidates=(cand_missing,),
        test_command=(sys.executable, "-S", "-m", "unittest", "test_smart.py"),
        timeout_seconds=30.0,
        require_pcc_proof=True,
    )
    receipt = run_patch_tournament(spec)
    assert receipt.all_failed is True
    assert receipt.winner_id is None
    ev = receipt.evaluations[0]
    assert ev.gate_outcome.pcc_ok is False
    assert "pcc_proof_missing" in ev.gate_outcome.disqualification_reasons

    # load_tournament_spec roundtrip preserves require_pcc_proof and pcc_envelope
    loaded = load_tournament_spec(spec.to_dict())
    assert loaded.require_pcc_proof is True
    assert "pcc_envelope" not in cand_missing.to_dict()


def test_frontier_reexports_all_pcc_symbols() -> None:
    assert frontier.SCHEMA_VERSION == patch_tournament.SCHEMA_VERSION
    expected_symbols = (
        "proof_carrying_smartscript",
        "CHECKER_VERSION",
        "S0_CONTRACT_IR_SCHEMA",
        "PCC_SCHEMA_VERSION",
        "EffectAuditResult",
        "ProofBindingV1",
        "ProofCarryingSmartScriptV1",
        "ProofVerificationResult",
        "S0ContractIR",
        "audit_effect_signature",
        "build_s0_contract_ir",
        "canonicalize_python_ast",
        "compile_proof_carrying_smartscript",
        "compute_proof_binding",
        "export_blood_s0_skeleton",
        "normalize_source",
        "verify_proof_envelope",
        "verify_candidate_pcc_proof",
    )
    for name in expected_symbols:
        assert hasattr(frontier, name), f"fractalpus.frontier missing {name}"
        assert name in frontier.__all__, f"fractalpus.frontier.__all__ missing {name}"


# ---------------------------------------------------------------------------
# Suite 6: Clean-Cache / Optional Replay
# ---------------------------------------------------------------------------


def test_verify_with_optional_pbt_and_mutation_replay() -> None:
    env = _compile_clean()
    res = verify_proof_envelope(
        env,
        no_cache=True,
        replay_pbt=True,
        replay_mutation_checks=True,
        hmac_key=TEST_KEY_PRIMARY,
    )
    assert res.valid is True
    assert res.pbt_replay_passed is True
    assert res.mutation_negative_passed is True
    assert res.no_cache is True
