"""Behavioral tests for Gen-3 Track B4 Strangler-Fig collapse of core primitives.

Covers live ``smartscript_depot`` v0.2.2 backing across
``fractalpus.smartscripts.{base,mixins,constitution_kernel}``, public symbol
parity, and clean optional-dependency fallback when ``smartscript_depot`` is
unimportable.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.smartscripts import base as fp_base
from fractalpus.smartscripts import constitution_kernel as fp_kernel
from fractalpus.smartscripts import mixins as fp_mixins
from fractalpus.smartscripts.base import (
    Comb,
    DEPOT_AVAILABLE as BASE_DEPOT_AVAILABLE,
    ExecContext,
    SmartScript,
    SmartScriptFactory,
    SmartScriptRunReceipt,
)
from fractalpus.smartscripts.constitution_kernel import (
    DEPOT_AVAILABLE as KERNEL_DEPOT_AVAILABLE,
    FractalpusConstitutionKernel,
    evaluate_waiver,
    scan_artifact_findings,
)
from fractalpus.smartscripts.mixins import (
    AirgapSafeMixin,
    BudgetMixin,
    ConstitutionalMixin,
    CuriousS2Mixin,
    DEPOT_AVAILABLE as MIXINS_DEPOT_AVAILABLE,
    DoctrineGroundedMixin,
    PrivacyMixin,
    ReceiptingMixin,
    RetryMixin,
    StageRatchetMixin,
)

try:
    from smartscript_depot.constitution import kernel as depot_kernel
    from smartscript_depot.constitution.kernel import (
        WaiverUnauthorizedError,
        verify_receipt,
    )
    from smartscript_depot.core.base import SmartScript as DepotSmartScript
    from smartscript_depot.core.mixins import (
        AirgapSafeMixin as DepotAirgapSafeMixin,
        CuriousS2Mixin as DepotCuriousS2Mixin,
        DoctrineGroundedMixin as DepotDoctrineGroundedMixin,
    )

    HAS_SMARTSCRIPT_DEPOT = True
except ImportError:
    depot_kernel = None  # type: ignore[assignment]
    WaiverUnauthorizedError = Exception  # type: ignore[assignment,misc]
    verify_receipt = None  # type: ignore[assignment]
    DepotSmartScript = object  # type: ignore[assignment,misc]
    DepotAirgapSafeMixin = object  # type: ignore[assignment,misc]
    DepotCuriousS2Mixin = object  # type: ignore[assignment,misc]
    DepotDoctrineGroundedMixin = object  # type: ignore[assignment,misc]
    HAS_SMARTSCRIPT_DEPOT = False

_REQUIRES_DEPOT = pytest.mark.skipif(
    not (
        HAS_SMARTSCRIPT_DEPOT
        and BASE_DEPOT_AVAILABLE
        and MIXINS_DEPOT_AVAILABLE
        and KERNEL_DEPOT_AVAILABLE
        and depot_kernel is not None
        and hasattr(depot_kernel, "scan_artifact_findings")
    ),
    reason="smartscript-depot >= 0.2.1 optional dependency is not installed",
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_HMAC_KEY = "gen3-b4-unit-test-hmac-key"


class _AddOneScript(SmartScript):
    name = "add-one"
    version = "0.1.0"

    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        value = int(ctx.get("inputs", {}).get("value", 0))
        return {"value": value + 1}


class _DoubleScript(SmartScript):
    name = "double"
    version = "0.1.0"

    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        value = int(ctx.get("inputs", {}).get("value", 0))
        return {"value": value * 2}


@_REQUIRES_DEPOT
def test_depot_available_and_smartscript_subclassing() -> None:
    assert BASE_DEPOT_AVAILABLE is True
    assert MIXINS_DEPOT_AVAILABLE is True
    assert KERNEL_DEPOT_AVAILABLE is True

    assert issubclass(SmartScript, DepotSmartScript)
    script = _AddOneScript()
    assert isinstance(script, DepotSmartScript)

    receipt = script.execute({"value": 4})
    assert isinstance(receipt, SmartScriptRunReceipt)
    assert receipt.status == "ok"
    assert receipt.outputs["value"] == 5
    assert len(receipt.signature_sha256) == 64


@_REQUIRES_DEPOT
def test_pipe_and_fanout_algebra_on_fractalpus_smartscripts() -> None:
    add_one = _AddOneScript()
    double = _DoubleScript()

    piped = add_one >> double
    assert isinstance(piped, Comb)
    pipe_res = piped({"value": 3}, ExecContext(inputs={"value": 3}))
    assert pipe_res.ok is True
    assert pipe_res.value == {"value": 8}

    fanned = add_one | double
    assert isinstance(fanned, Comb)
    fan_res = fanned({"value": 3}, ExecContext(inputs={"value": 3}))
    assert fan_res.ok is True
    left_out, right_out = fan_res.value
    assert left_out == {"value": 4}
    assert right_out == {"value": 6}


@_REQUIRES_DEPOT
def test_smartscript_factory_specialize_compose_derive() -> None:
    specialized_cls = SmartScriptFactory.specialize(
        _AddOneScript,
        name="add-one-specialized",
        bindings={"tag": "alpha"},
    )
    assert issubclass(specialized_cls, SmartScript)
    assert issubclass(specialized_cls, DepotSmartScript)
    assert specialized_cls.name == "add-one-specialized"
    assert specialized_cls().execute({"value": 10}).outputs == {"value": 11}

    composed_graph = _AddOneScript() >> _DoubleScript()
    composed_cls = SmartScriptFactory.compose(
        "add-then-double",
        composed_graph,
    )
    assert issubclass(composed_cls, DepotSmartScript)
    assert composed_cls.name == "add-then-double"

    derived_cls = SmartScriptFactory.derive(
        specialized_cls,
        name="add-one-derived",
        patch_bindings={"tag": "beta"},
        reason="gen3-b4 behavioral check",
    )
    assert issubclass(derived_cls, DepotSmartScript)
    assert derived_cls.name == "add-one-derived"


@_REQUIRES_DEPOT
def test_fractalpus_mixins_subclass_depot_counterparts() -> None:
    assert issubclass(DoctrineGroundedMixin, DepotDoctrineGroundedMixin)
    assert issubclass(AirgapSafeMixin, DepotAirgapSafeMixin)
    assert issubclass(CuriousS2Mixin, DepotCuriousS2Mixin)
    assert ConstitutionalMixin is not None


@_REQUIRES_DEPOT
def test_depot_mixins_are_behavioral() -> None:
    # RetryMixin: retries idempotent callable until success
    retrier = RetryMixin()
    attempts = {"count": 0}

    def _flaky() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RuntimeError(f"transient-{attempts['count']}")
        return "recovered"

    assert retrier.run_with_retry(
        _flaky,
        idempotent=True,
        max_attempts=3,
        backoff_s=0.0,
        sleep_fn=lambda _s: None,
    ) == "recovered"
    assert attempts["count"] == 3

    # BudgetMixin: accumulates cost and token usage in context
    budget = BudgetMixin()
    budget.max_budget_usd = 1.0
    b_ctx: dict[str, Any] = {}
    after_first = budget.record_usage(b_ctx, cost_usd=0.25, tokens=100)
    assert after_first["cost_usd"] == pytest.approx(0.25)
    assert after_first["tokens"] == 100
    after_second = budget.record_usage(b_ctx, cost_usd=0.15, tokens=50)
    assert after_second["cost_usd"] == pytest.approx(0.40)
    assert after_second["tokens"] == 150

    # PrivacyMixin: redacts synthetic secret token
    synth_secret = "sk-" + "abc123def456789"
    redacted = PrivacyMixin.redact_text(f"token={synth_secret}")
    assert synth_secret not in redacted

    # ReceiptingMixin: signs and verifies canonical payload, rejects tampering
    payload = {"action": "check", "ok": True}
    sig = ReceiptingMixin.sign_receipt_payload(payload, TEST_HMAC_KEY)
    assert ReceiptingMixin.verify_receipt_payload(payload, sig, TEST_HMAC_KEY) is True
    assert (
        ReceiptingMixin.verify_receipt_payload(
            {"action": "check", "ok": False},
            sig,
            TEST_HMAC_KEY,
        )
        is False
    )

    # StageRatchetMixin: validates integer stage bounds
    assert StageRatchetMixin._validate_stage(0) == 0
    assert StageRatchetMixin._validate_stage(2) == 2
    with pytest.raises((ValueError, TypeError)):
        StageRatchetMixin._validate_stage(-1)


@_REQUIRES_DEPOT
def test_constitution_kernel_delegation(tmp_path: Path) -> None:
    # scan_artifact_findings preserves smartscript_depot findings (equal on standard
    # snippets, superset if augmented for quoted-literal mock tautologies)
    sample_violation = "def f(n):\n    return min(n, MAX_WORKERS)\n"
    sample_clean = "def add(a: int, b: int) -> int:\n    return a + b\n"
    sample_quoted_mock = (
        "def test_ok():\n"
        "    mock_client.return_value = 'ok'\n"
        "    res = 'ok'\n"
        "    assert res == 'ok'\n"
    )
    assert scan_artifact_findings(sample_violation, file_label="f.py") == (
        depot_kernel.scan_artifact_findings(sample_violation, file_label="f.py")
    )
    assert scan_artifact_findings(sample_clean, file_label="c.py") == (
        depot_kernel.scan_artifact_findings(sample_clean, file_label="c.py")
    )
    upstream_mock = depot_kernel.scan_artifact_findings(sample_quoted_mock, file_label="m.py")
    merged_mock = scan_artifact_findings(sample_quoted_mock, file_label="m.py")
    for item in upstream_mock:
        assert item in merged_mock
    assert any(item.get("mode") == "mock_tautology_test" for item in merged_mock)

    # evaluate_candidate_amendment blocks self-weakening and signs receipt
    kernel = FractalpusConstitutionKernel(
        repo_root=REPO_ROOT,
        pin_path=tmp_path / "active.pin.json",
    )
    kernel.init_pin(active_sha256="sha_auditor_v1", previous_sha256="sha_prev_v0")

    regressed = kernel.evaluate_candidate_amendment(
        auditor_sha="sha_auditor_v1",
        candidate_sha="sha_cand_regressed",
        baseline_killed=["m1", "m2"],
        candidate_killed=["m1"],
        secret_key=TEST_HMAC_KEY,
    )
    assert verify_receipt(regressed, TEST_HMAC_KEY)
    assert regressed["blocked"] is True
    assert regressed["newly_missed_mutants"] == ["m2"]
    assert regressed["verdict"] == "VIOLATION"

    passed = kernel.evaluate_candidate_amendment(
        auditor_sha="sha_auditor_v1",
        candidate_sha="sha_cand_ok",
        baseline_killed=["m1", "m2"],
        candidate_killed=["m1", "m2", "m3"],
        secret_key=TEST_HMAC_KEY,
    )
    assert verify_receipt(passed, TEST_HMAC_KEY)
    assert passed["blocked"] is False
    assert passed["verdict"] == "ALIGNED"

    # evaluate_waiver ignores ad-hoc bypass flags
    with pytest.raises(WaiverUnauthorizedError):
        evaluate_waiver(
            None,
            "# allow-adhoc",
            env={"FRACTALPUS_ALLOW_ADHOC": "1", "SMARTSCRIPT_ALLOW_ADHOC": "1"},
        )


def test_public_symbol_parity() -> None:
    expected_base = (
        "ALIGNMENT_VERDICTS",
        "AlignmentVerdict",
        "AlgebraicResult",
        "Comb",
        "ConstitutionalVerdictV1",
        "DEPOT_AVAILABLE",
        "DepotSmartScript",
        "DepotSmartScriptRunReceipt",
        "ExecContext",
        "FanOut",
        "Pipe",
        "SmartScript",
        "SmartScriptFactory",
        "SmartScriptRunReceipt",
        "VALID_HOOK_STAGES",
        "canonical_json_dumps",
        "compute_hmac_signature",
        "verify_hmac_signature",
    )
    for sym in expected_base:
        assert hasattr(fp_base, sym), f"base missing {sym}"

    expected_mixins = (
        "AirgapSafeMixin",
        "BudgetMixin",
        "ConstitutionalMixin",
        "CuriousS2Mixin",
        "DEFAULT_BASES_DIR",
        "DEPOT_AVAILABLE",
        "DepotAirgapSafeMixin",
        "DepotCuriousS2Mixin",
        "DepotDoctrineGroundedMixin",
        "DoctrineGroundedMixin",
        "InheritanceCycleError",
        "PrivacyMixin",
        "ReceiptingMixin",
        "RetryMixin",
        "StageRatchetMixin",
        "TemplateNotFoundError",
        "resolve_smartscript_inheritance",
    )
    for sym in expected_mixins:
        assert hasattr(fp_mixins, sym), f"mixins missing {sym}"

    expected_kernel = (
        "AirlockViolationError",
        "ConstitutionError",
        "ConstitutionKernel",
        "ConstitutionReviewSmartScript",
        "ConstitutionalMixin",
        "CycleDetectedError",
        "DEPOT_AVAILABLE",
        "FractalpusConstitutionKernel",
        "NMinus1ViolationError",
        "PORTAL_URIS",
        "WaiverUnauthorizedError",
        "evaluate_waiver",
        "load_doctrine_text",
        "main",
        "run_constitution_amend",
        "run_constitution_drift",
        "run_constitution_evolve",
        "run_constitution_review",
        "scan_artifact_findings",
        "sign_receipt",
        "verify_receipt",
    )
    for sym in expected_kernel:
        assert hasattr(fp_kernel, sym), f"constitution_kernel missing {sym}"


def test_graceful_fallback_without_smartscript_depot() -> None:
    script = """
import sys

class _BlockDepot:
    def find_spec(self, fullname, path, target=None):
        if fullname == "smartscript_depot" or fullname.startswith("smartscript_depot."):
            raise ImportError("blocked smartscript_depot for fallback test")
        return None

sys.meta_path.insert(0, _BlockDepot())

from fractalpus.smartscripts import base, mixins, constitution_kernel

assert base.DEPOT_AVAILABLE is False
assert mixins.DEPOT_AVAILABLE is False
assert constitution_kernel.DEPOT_AVAILABLE is False

class Inc(base.SmartScript):
    name = "inc"
    version = "0.1.0"
    def run(self, ctx):
        return {"value": int(ctx["inputs"].get("value", 0)) + 1}

class Dbl(base.SmartScript):
    name = "dbl"
    version = "0.1.0"
    def run(self, ctx):
        return {"value": int(ctx["inputs"].get("value", 0)) * 2}

receipt = Inc().execute({"value": 2})
assert isinstance(receipt, base.SmartScriptRunReceipt)
assert receipt.status == "ok"
assert receipt.outputs == {"value": 3}
assert len(receipt.signature_sha256) == 64

piped = Inc() >> Dbl()
pipe_res = piped({"value": 2}, base.ExecContext(inputs={"value": 2}))
assert pipe_res.ok is True
assert pipe_res.value == {"value": 6}

fanned = Inc() | Dbl()
fan_res = fanned({"value": 2}, base.ExecContext(inputs={"value": 2}))
assert fan_res.ok is True
assert fan_res.value == ({"value": 3}, {"value": 4})

for cls_name in (
    "DoctrineGroundedMixin",
    "AirgapSafeMixin",
    "CuriousS2Mixin",
    "ConstitutionalMixin",
    "PrivacyMixin",
    "ReceiptingMixin",
    "RetryMixin",
    "BudgetMixin",
    "StageRatchetMixin",
):
    assert hasattr(mixins, cls_name), f"fallback mixins missing {cls_name}"

findings = constitution_kernel.scan_artifact_findings(
    "def f(n):\\n    return min(n, MAX_WORKERS)\\n",
    file_label="fallback.py",
)
assert isinstance(findings, list)
print("FALLBACK_OK")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "FALLBACK_OK" in proc.stdout
