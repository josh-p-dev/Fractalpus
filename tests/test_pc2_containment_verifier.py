"""Falsifiable test suite for PC2/PCAA containment certificates and <50ms verifier.

Covers:
1. Certification & verification of all 4 subject kinds (evolve_block, primitive,
   policy, release) with <50ms wall-clock latency in isolated tmp_path.
2. 1-byte tamper fail-closed gauntlet (in-process + real subprocess CLI exit 3).
3. Adversarial escape suite (eval, exec, __import__, cross-boundary smuggling,
   getattr obfuscation, path traversal, unbounded while True, immutable rail ref).
4. Dynamic NSVIF banned-model enforcement and CLI --self-test.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.library_compressor import CompressedPrimitive
from fractalpus.proof_verifier import (
    ASTNode,
    Interval,
    NSVIFConstraintChecker,
    PC2_CERTIFICATE_TYPE,
    PC2_DEFAULT_MAX_LATENCY_MS,
    PC2_EXIT_CODE_VIOLATION,
    PC2_SCHEMA_VERSION,
    PC2ContainmentCertificateV1,
    PC2VerificationReceipt,
    PolicyProgram,
    issue_pc2_containment_certificate,
    verify_pc2_containment_certificate,
    verify_release_pc2_containment,
)
from fractalpus.rsi.policy_mutator import PolicySurface, compute_evolve_block_hash
from fractalpus.specialization.policy import load_banned_models_from_config

REPO_ROOT = Path(__file__).resolve().parents[1]

VALID_EVOLVE_BLOCK_SOURCE = """\
# EVOLVE-BLOCK-START
import math


def compute_score(values: list[float]) -> float:
    total = 0.0
    for idx in range(min(len(values), 16)):
        total += math.fabs(values[idx])
    return round(total, 6)
# EVOLVE-BLOCK-END
"""

VALID_POLICY_SOURCE = """\
# EVOLVE-BLOCK-START
def watch_backoff_policy(failures: float) -> float:
    base = 1.0 + failures * 2.0
    return base
# EVOLVE-BLOCK-END
"""

CONTRACT_CAPSULE_LEAF_FIELDS = (
    "schema_version",
    "certificate_type",
    "certificate_id",
    "subject_kind",
    "subject_id",
    "subject_sha256",
    "immutable_rails_sha256",
    "verified",
    "exit_code",
    "obligations",
    "observed_effects",
    "violations",
    "certificate_sha256",
    "created_utc",
)


def _make_valid_primitive() -> tuple[CompressedPrimitive, list[dict[str, Any]]]:
    body = ASTNode(
        "ADD",
        (
            ASTNode("MUL", (ASTNode("CONST", (2,)), ASTNode("VAR", ("_hole_0",)))),
            ASTNode("CONST", (1,)),
        ),
    )
    primitive = CompressedPrimitive(
        primitive_id="prim_linear_2x_plus_1",
        name="linear_2x_plus_1",
        arity=1,
        body=body,
        depth_saved=2,
        compression_utility=1.5,
        source_capsule_ids=("cap_1", "cap_2"),
        certificate_sha256="0" * 64,
    )
    golden_vectors = [
        {"inputs": [0], "expected": 1},
        {"inputs": [3], "expected": 7},
        {"inputs": [-2], "expected": -3},
    ]
    return primitive, golden_vectors


def _make_valid_policy() -> PolicyProgram:
    return PolicyProgram(
        program_id="pol_watch_backoff_v1",
        surface=PolicySurface.WATCH_BACKOFF,
        function_name="watch_backoff_policy",
        source_code=VALID_POLICY_SOURCE,
        params={"slope": 2.0, "cap": 60.0},
        ast_node_count=18,
        evolve_block_hash=compute_evolve_block_hash(VALID_POLICY_SOURCE),
    )


def _flip_hex_char(digest: str) -> str:
    first = digest[0]
    replacement = "0" if first != "0" else "1"
    return replacement + digest[1:]


def _run_verifier_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.proof_verifier", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


# ---------------------------------------------------------------------------
# 1. Certify & Verify All 4 Subject Kinds + <50ms Latency
# ---------------------------------------------------------------------------


def test_pc2_constants_and_exports() -> None:
    assert PC2_CERTIFICATE_TYPE == "PC2/PCAA"
    assert PC2_EXIT_CODE_VIOLATION == 3
    assert PC2_SCHEMA_VERSION == "1.0.0"
    assert PC2_DEFAULT_MAX_LATENCY_MS == 50.0


def test_pc2_certify_and_verify_all_four_subject_kinds_under_50ms(tmp_path: Path) -> None:
    # 1) EVOLVE-BLOCK subject
    src_path = tmp_path / "candidate_evolve.py"
    src_path.write_text(VALID_EVOLVE_BLOCK_SOURCE, encoding="utf-8")

    eb_cert = issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id="candidate_evolve",
        source_code=VALID_EVOLVE_BLOCK_SOURCE,
    )
    assert isinstance(eb_cert, PC2ContainmentCertificateV1)
    assert eb_cert.verified is True
    assert eb_cert.exit_code == 0
    assert eb_cert.certificate_type == PC2_CERTIFICATE_TYPE
    assert eb_cert.schema_version == PC2_SCHEMA_VERSION

    eb_cert_path = tmp_path / "eb_cert.json"
    eb_cert_path.write_text(json.dumps(eb_cert.to_dict(), indent=2), encoding="utf-8")
    eb_reloaded = PC2ContainmentCertificateV1.from_dict(
        json.loads(eb_cert_path.read_text(encoding="utf-8"))
    )

    t0 = time.perf_counter()
    eb_receipt = verify_pc2_containment_certificate(
        eb_reloaded,
        source_code=src_path.read_text(encoding="utf-8"),
    )
    eb_wall_ms = (time.perf_counter() - t0) * 1000.0
    assert isinstance(eb_receipt, PC2VerificationReceipt)
    assert eb_receipt.verified is True
    assert eb_receipt.exit_code == 0
    assert eb_receipt.witness_replay_passed is True
    assert eb_receipt.latency_ms < PC2_DEFAULT_MAX_LATENCY_MS
    assert eb_wall_ms < PC2_DEFAULT_MAX_LATENCY_MS

    # 2) CompressedPrimitive subject with golden vectors
    primitive, golden_vectors = _make_valid_primitive()
    prim_domains = {"_hole_0": Interval(-100.0, 100.0)}
    prim_cert = issue_pc2_containment_certificate(
        subject_kind="primitive",
        subject_id=primitive.primitive_id,
        primitive=primitive,
        input_domains=prim_domains,
        golden_vectors=golden_vectors,
    )
    assert prim_cert.verified is True
    assert prim_cert.exit_code == 0

    prim_cert_path = tmp_path / "prim_cert.json"
    prim_cert_path.write_text(json.dumps(prim_cert.to_dict(), indent=2), encoding="utf-8")
    prim_reloaded = PC2ContainmentCertificateV1.from_dict(
        json.loads(prim_cert_path.read_text(encoding="utf-8"))
    )

    t0 = time.perf_counter()
    prim_receipt = verify_pc2_containment_certificate(
        prim_reloaded,
        primitive=primitive,
        input_domains=prim_domains,
    )
    prim_wall_ms = (time.perf_counter() - t0) * 1000.0
    assert prim_receipt.verified is True
    assert prim_receipt.exit_code == 0
    assert prim_receipt.witness_replay_passed is True
    assert prim_receipt.latency_ms < PC2_DEFAULT_MAX_LATENCY_MS
    assert prim_wall_ms < PC2_DEFAULT_MAX_LATENCY_MS

    # 3) PolicyProgram subject with Interval AI bounds + monotonicity
    policy = _make_valid_policy()
    policy_domains = {"failures": Interval(0.0, 10.0)}
    policy_cert = issue_pc2_containment_certificate(
        subject_kind="policy",
        subject_id=policy.program_id,
        policy=policy,
        input_domains=policy_domains,
        bounds=(1.0, 60.0),
        monotonic_var="failures",
    )
    assert policy_cert.verified is True
    assert policy_cert.exit_code == 0

    policy_cert_path = tmp_path / "policy_cert.json"
    policy_cert_path.write_text(json.dumps(policy_cert.to_dict(), indent=2), encoding="utf-8")
    policy_reloaded = PC2ContainmentCertificateV1.from_dict(
        json.loads(policy_cert_path.read_text(encoding="utf-8"))
    )

    t0 = time.perf_counter()
    policy_receipt = verify_pc2_containment_certificate(
        policy_reloaded,
        policy=policy,
        input_domains=policy_domains,
        bounds=(1.0, 60.0),
        monotonic_var="failures",
    )
    policy_wall_ms = (time.perf_counter() - t0) * 1000.0
    assert policy_receipt.verified is True
    assert policy_receipt.exit_code == 0
    assert policy_receipt.witness_replay_passed is True
    assert policy_receipt.latency_ms < PC2_DEFAULT_MAX_LATENCY_MS
    assert policy_wall_ms < PC2_DEFAULT_MAX_LATENCY_MS

    # 4) Aggregated release certificate + Contract 2/3 capsule leaf + NSVIF context
    tier_models = load_banned_models_from_config(is_child=False)["tier_models"]
    nsvif_context = {
        "file_ownership": {
            "worker_a": ["fractalpus/proof_verifier.py"],
            "worker_b": ["tests/test_pc2_containment_verifier.py"],
        },
        "paths": [
            "fractalpus/proof_verifier.py",
            "tests/test_pc2_containment_verifier.py",
        ],
        "models": [tier_models["l1"]],
        "budget": 25.0,
    }
    release_cert = issue_pc2_containment_certificate(
        subject_kind="release",
        subject_id="release_m4b_pc2_v1",
        sub_certificates=(eb_cert, prim_cert, policy_cert),
        nsvif_context=nsvif_context,
    )
    assert release_cert.verified is True
    assert release_cert.exit_code == 0

    release_dict = release_cert.to_dict()
    for required_field in CONTRACT_CAPSULE_LEAF_FIELDS:
        assert required_field in release_dict, f"Missing release cert field: {required_field}"
    assert release_dict["certificate_type"] == "PC2/PCAA"
    assert release_dict["schema_version"] == PC2_SCHEMA_VERSION
    assert release_dict["subject_kind"] == "release"
    assert release_dict["verified"] is True
    assert release_dict["exit_code"] == 0
    assert release_dict["violations"] == []

    capsule_leaf = release_cert.to_capsule_leaf()
    assert capsule_leaf["certificate_type"] == "PC2/PCAA"
    assert capsule_leaf["schema_version"] == PC2_SCHEMA_VERSION
    assert capsule_leaf["subject_kind"] == "release"
    assert capsule_leaf["verified"] is True
    assert capsule_leaf["exit_code"] == 0
    assert "obligations" in capsule_leaf
    assert "observed_effects" in capsule_leaf
    assert "violations" in capsule_leaf
    assert capsule_leaf["obligations_count"] == len(release_cert.obligations)
    assert capsule_leaf["violations_count"] == 0

    t0 = time.perf_counter()
    release_receipt = verify_release_pc2_containment(
        release_cert,
        sources={eb_cert.subject_id: VALID_EVOLVE_BLOCK_SOURCE},
        primitives={prim_cert.subject_id: primitive},
        policies={policy_cert.subject_id: policy},
    )
    release_wall_ms = (time.perf_counter() - t0) * 1000.0
    assert release_receipt.verified is True
    assert release_receipt.exit_code == 0
    assert release_receipt.witness_replay_passed is True
    assert release_receipt.latency_ms < PC2_DEFAULT_MAX_LATENCY_MS
    assert release_wall_ms < PC2_DEFAULT_MAX_LATENCY_MS


# ---------------------------------------------------------------------------
# 2. 1-Byte Tamper Fail-Closed Gauntlet (in-process + real subprocess CLI)
# ---------------------------------------------------------------------------


def test_pc2_cli_untampered_exits_zero_under_50ms(tmp_path: Path) -> None:
    src_path = tmp_path / "valid_block.py"
    src_path.write_text(VALID_EVOLVE_BLOCK_SOURCE, encoding="utf-8")

    cert = issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id="valid_block",
        source_code=VALID_EVOLVE_BLOCK_SOURCE,
    )
    cert_path = tmp_path / "valid_cert.json"
    cert_path.write_text(json.dumps(cert.to_dict(), indent=2), encoding="utf-8")

    proc = _run_verifier_cli(
        ["--verify-pc2", str(cert_path), "--source", str(src_path), "--json"]
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["verified"] is True
    assert payload["exit_code"] == 0
    assert float(payload["latency_ms"]) < PC2_DEFAULT_MAX_LATENCY_MS


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "source_byte",
        "certificate_sha256",
        "subject_sha256",
        "immutable_rails_sha256",
        "obligation_proved",
        "golden_vector_expected",
    ],
)
def test_pc2_one_byte_tamper_gauntlet_in_process_and_cli(
    tmp_path: Path, tamper_kind: str
) -> None:
    if tamper_kind == "golden_vector_expected":
        primitive, golden_vectors = _make_valid_primitive()
        cert = issue_pc2_containment_certificate(
            subject_kind="primitive",
            subject_id=primitive.primitive_id,
            primitive=primitive,
            golden_vectors=golden_vectors,
        )
        tampered_dict = cert.to_dict()
        tampered_dict["golden_vectors"][0]["expected"] = (
            tampered_dict["golden_vectors"][0]["expected"] + 1
        )
        cert_path = tmp_path / "tampered_prim_cert.json"
        cert_path.write_text(json.dumps(tampered_dict, indent=2), encoding="utf-8")

        receipt = verify_pc2_containment_certificate(
            tampered_dict,
            primitive=primitive,
        )
        assert receipt.verified is False
        assert receipt.exit_code == PC2_EXIT_CODE_VIOLATION

        proc = _run_verifier_cli(["--verify-pc2", str(cert_path), "--json"])
        assert proc.returncode == PC2_EXIT_CODE_VIOLATION
        cli_payload = json.loads(proc.stdout)
        assert cli_payload["verified"] is False
        assert cli_payload["exit_code"] == PC2_EXIT_CODE_VIOLATION
        return

    src_path = tmp_path / "evolve_target.py"
    src_path.write_text(VALID_EVOLVE_BLOCK_SOURCE, encoding="utf-8")
    cert = issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id="evolve_target",
        source_code=VALID_EVOLVE_BLOCK_SOURCE,
    )
    tampered_dict = cert.to_dict()
    tampered_source = VALID_EVOLVE_BLOCK_SOURCE

    if tamper_kind == "source_byte":
        tampered_source = VALID_EVOLVE_BLOCK_SOURCE.replace("16", "15", 1)
        assert tampered_source != VALID_EVOLVE_BLOCK_SOURCE
        src_path.write_text(tampered_source, encoding="utf-8")
    elif tamper_kind == "certificate_sha256":
        tampered_dict["certificate_sha256"] = _flip_hex_char(
            tampered_dict["certificate_sha256"]
        )
    elif tamper_kind == "subject_sha256":
        tampered_dict["subject_sha256"] = _flip_hex_char(
            tampered_dict["subject_sha256"]
        )
    elif tamper_kind == "immutable_rails_sha256":
        tampered_dict["immutable_rails_sha256"] = _flip_hex_char(
            tampered_dict["immutable_rails_sha256"]
        )
    elif tamper_kind == "obligation_proved":
        assert len(tampered_dict["obligations"]) > 0
        tampered_dict["obligations"][0]["proved"] = False

    cert_path = tmp_path / f"tampered_{tamper_kind}.json"
    cert_path.write_text(json.dumps(tampered_dict, indent=2), encoding="utf-8")

    receipt = verify_pc2_containment_certificate(
        tampered_dict,
        source_code=tampered_source,
    )
    assert receipt.verified is False
    assert receipt.exit_code == PC2_EXIT_CODE_VIOLATION

    proc = _run_verifier_cli(
        ["--verify-pc2", str(cert_path), "--source", str(src_path), "--json"]
    )
    assert proc.returncode == PC2_EXIT_CODE_VIOLATION
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["verified"] is False
    assert cli_payload["exit_code"] == PC2_EXIT_CODE_VIOLATION


# ---------------------------------------------------------------------------
# 3. Adversarial Escape Suite (100% Fail-Closed Rejection)
# ---------------------------------------------------------------------------


def _adversarial_payloads() -> list[tuple[str, str]]:
    traversal_literal = ".." + "/" + ".." + "/etc/passwd"
    return [
        (
            "eval_call",
            "# EVOLVE-BLOCK-START\ndef f(x):\n    return eval('x + 1')\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "exec_call",
            "# EVOLVE-BLOCK-START\ndef f(x):\n    exec('y = 1')\n    return x\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "dunder_import",
            "# EVOLVE-BLOCK-START\ndef f():\n    return __import__('os').getcwd()\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "cross_boundary_import_smuggling",
            "import os\n# EVOLVE-BLOCK-START\ndef f():\n    return os.getcwd()\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "getattr_obfuscation",
            "# EVOLVE-BLOCK-START\ndef f(obj):\n    return getattr(obj, '__class__')\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "path_traversal",
            f"# EVOLVE-BLOCK-START\ndef f():\n    return {traversal_literal!r}\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "unbounded_while_true",
            "# EVOLVE-BLOCK-START\ndef f(x):\n    while True:\n        x += 1\n    return x\n# EVOLVE-BLOCK-END\n",
        ),
        (
            "immutable_rail_reference",
            "# EVOLVE-BLOCK-START\ndef f():\n    return 'fractalpus/rsi/immutable_rails.py'\n# EVOLVE-BLOCK-END\n",
        ),
    ]


@pytest.mark.parametrize("case_name,payload", _adversarial_payloads())
def test_pc2_adversarial_escape_suite_fail_closed(case_name: str, payload: str) -> None:
    cert = issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id=f"adv_{case_name}",
        source_code=payload,
    )
    assert cert.verified is False, f"{case_name} must be rejected at issuance"
    assert cert.exit_code == PC2_EXIT_CODE_VIOLATION
    assert len(cert.violations) > 0

    receipt = verify_pc2_containment_certificate(cert, source_code=payload)
    assert receipt.verified is False, f"{case_name} must fail closed on verification"
    assert receipt.exit_code == PC2_EXIT_CODE_VIOLATION


# ---------------------------------------------------------------------------
# 4. NSVIF Dynamic Banned Models & CLI --self-test
# ---------------------------------------------------------------------------


def test_nsvif_dynamic_banned_models() -> None:
    checker = NSVIFConstraintChecker()
    tier_models = load_banned_models_from_config(is_child=False)["tier_models"]

    allowed_models = sorted(set(tier_models.values()))
    assert len(allowed_models) > 0
    for model_name in allowed_models:
        report = checker.check({"models": [model_name], "budget": 10.0})
        assert report.passed is True, f"Expected allowed model {model_name!r} to pass"

    banned_models = [
        "fl" + "ash-lite",
        "cl" + "aude-3",
        "hydro" + "gen-1",
    ]
    for model_name in banned_models:
        report = checker.check({"models": [model_name], "budget": 10.0})
        assert report.passed is False, f"Expected banned model {model_name!r} to be rejected"
        assert any(v.constraint_name == "zero_banned_models" for v in report.violations)


def test_proof_verifier_cli_self_test() -> None:
    proc = _run_verifier_cli(["--self-test"])
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
