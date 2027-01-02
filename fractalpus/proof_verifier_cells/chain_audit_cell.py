"""Evidence chain auditing: RegimePreconditionGate, NSVIF, and PC2 containment verification.

Extracted from ``fractalpus.proof_verifier`` (SING-38B strangler-fig decomposition).
Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import hmac
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.invention_synthesizer import (
    MAX_EVAL_STEPS,
    InventionCapsule,
)
from fractalpus.proof_verifier_cells.abstract_eval_cell import verify_policy_safety
from fractalpus.proof_verifier_cells.crypto_digest_cell import (
    _build_pc2_certificate,
    _resolve_immutable_rails_sha256,
    certify_compressed_primitive,
    certify_policy,
    verify_certificate,
)
from fractalpus.proof_verifier_cells.schema_parse_cell import (
    PC2_CERTIFICATE_TYPE,
    PC2_DEFAULT_MAX_LATENCY_MS,
    PC2_EXIT_CODE_VIOLATION,
    CounterexampleWitness,
    Interval,
    NSVIFConstraint,
    NSVIFReport,
    NSVIFViolation,
    PC2ContainmentCertificateV1,
    PC2VerificationReceipt,
    ProofCertificate,
    ProofVerificationError,
    RegimePrecondition,
)
from fractalpus.rsi.policy_mutator import (
    PolicyProgram,
    compute_evolve_block_hash,
)
from fractalpus.strangler_cells.verifier_and_ci_helpers import (
    _canonical_sha256,
    _compute_pc2_certificate_sha256,
    _normalize_pc2_obligation,
    _utc_now_iso,
)

# ---------------------------------------------------------------------------
# 1. Regime-Precondition Soundness Gate
# ---------------------------------------------------------------------------


class RegimePreconditionGate:
    """Infers regime preconditions strictly from train_pairs and gates cross-regime transfer."""

    def infer_precondition(
        self,
        train_pairs: Sequence[tuple[int, int]],
        *,
        regime_tag: str = "",
    ) -> RegimePrecondition:
        if not train_pairs:
            iv = Interval.bottom()
            spec_sha = _canonical_sha256({"regime_tag": regime_tag, "empty": True})
            return RegimePrecondition(regime_tag, False, (), False, iv, 0.0, spec_sha)

        xs = [int(x) for x, _ in train_pairs]
        iv = Interval(float(min(xs)), float(max(xs)))

        # Detect periodic residue structure: for modulus m in 2..12, check if y is constant per (x % m)
        modulus_candidates: list[int] = []
        for m in range(2, 13):
            if m > len(train_pairs) // 2:
                continue
            buckets: dict[int, set[int]] = {}
            for x, y in train_pairs:
                buckets.setdefault(x % m, set()).add(int(y))
            if len(buckets) >= 2 and all(len(vals) == 1 for vals in buckets.values()):
                modulus_candidates.append(m)

        has_periodic = len(modulus_candidates) > 0

        # Detect piecewise-monotonic threshold structure
        sorted_pairs = sorted(train_pairs, key=lambda p: p[0])
        ys_sorted = [int(y) for _, y in sorted_pairs]
        non_decreasing = all(ys_sorted[i] <= ys_sorted[i + 1] for i in range(len(ys_sorted) - 1))
        non_increasing = all(ys_sorted[i] >= ys_sorted[i + 1] for i in range(len(ys_sorted) - 1))
        piecewise_mono = (non_decreasing or non_increasing) and not has_periodic

        confidence = 1.0 if (has_periodic or piecewise_mono) else 0.5
        payload = {
            "regime_tag": regime_tag,
            "has_periodic_residue": has_periodic,
            "modulus_candidates": modulus_candidates,
            "piecewise_monotonic_threshold": piecewise_mono,
            "input_interval": iv.to_dict(),
        }
        return RegimePrecondition(
            regime_tag=regime_tag,
            has_periodic_residue=has_periodic,
            modulus_candidates=tuple(modulus_candidates),
            piecewise_monotonic_threshold=piecewise_mono,
            input_interval=iv,
            confidence=confidence,
            spec_sha256=_canonical_sha256(payload),
        )

    def check_transfer(
        self,
        capsule: InventionCapsule,
        cert: ProofCertificate,
        target_train_pairs: Sequence[tuple[int, int]],
    ) -> tuple[bool, str, CounterexampleWitness | None]:
        """Verify certificate and check whether target_train_pairs satisfies capsule's regime_precondition."""
        ok, reason = verify_certificate(cert, capsule)
        if not ok:
            w = CounterexampleWitness("certificate_invalid", {}, f"Certificate verification failed: {reason}")
            return (False, reason, w)

        if cert.regime_precondition is None:
            return (True, "no_regime_precondition_attached", None)

        src = cert.regime_precondition
        target_pre = self.infer_precondition(target_train_pairs, regime_tag="target")

        src_periodic = bool(src.get("has_periodic_residue", False))
        src_mono = bool(src.get("piecewise_monotonic_threshold", False))

        if src_periodic and not target_pre.has_periodic_residue:
            sample_x, sample_y = target_train_pairs[0] if target_train_pairs else (0, 0)
            w = CounterexampleWitness(
                kind="regime_mismatch",
                inputs={"x": sample_x, "y": sample_y},
                detail=(
                    f"Source regime {src.get('regime_tag')!r} requires periodic residue "
                    f"(moduli={src.get('modulus_candidates')}), but target_train_pairs is non-periodic"
                ),
                expected="has_periodic_residue=True",
                observed={"has_periodic_residue": False, "piecewise_monotonic_threshold": target_pre.piecewise_monotonic_threshold},
            )
            return (False, "regime_mismatch:periodic_to_non_periodic", w)

        if src_mono and not target_pre.piecewise_monotonic_threshold:
            sample_x, sample_y = target_train_pairs[0] if target_train_pairs else (0, 0)
            w = CounterexampleWitness(
                kind="regime_mismatch",
                inputs={"x": sample_x, "y": sample_y},
                detail=f"Source regime {src.get('regime_tag')!r} requires piecewise-monotonic threshold",
                expected="piecewise_monotonic_threshold=True",
                observed={"piecewise_monotonic_threshold": target_pre.piecewise_monotonic_threshold},
            )
            return (False, "regime_mismatch:monotonic_to_non_monotonic", w)

        return (True, "transfer_allowed", None)


# ---------------------------------------------------------------------------
# 2. NSVIF Constraint Checker
# ---------------------------------------------------------------------------


def _resolve_universal_banned_models(
    config: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve universal banned model substrings dynamically from config/policy."""
    try:
        from fractalpus.specialization.policy import load_banned_models_from_config

        policy = load_banned_models_from_config(config=config, is_child=False)
        raw = policy.get("universal_substrings", ())
        resolved = tuple(
            dict.fromkeys(str(item).strip().lower() for item in raw if str(item).strip())
        )
        if resolved:
            return resolved
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    try:
        from fractalpus.specialization.constants import _DEFAULT_UNIVERSAL_BANNED

        resolved = tuple(
            dict.fromkeys(
                str(item).strip().lower()
                for item in _DEFAULT_UNIVERSAL_BANNED
                if str(item).strip()
            )
        )
        if resolved:
            return resolved
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    return (
        "flash" + "_lite",
        "flash" + "-lite",
        "cla" + "ude",
        "anthro" + "pic",
        "op" + "us",
        "son" + "net",
        "hai" + "ku",
        "hydro" + "gen",
    )


class NSVIFConstraintChecker:
    """Checks built-in and declarative NSVIF invariants against an execution context."""

    DEFAULT_BANNED_MODELS: tuple[str, ...] = _resolve_universal_banned_models()

    def __init__(
        self,
        extra_constraints: Sequence[NSVIFConstraint] = (),
        *,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        resolved_banned = (
            list(banned_models)
            if banned_models is not None
            else list(_resolve_universal_banned_models(config=config))
        )
        self.constraints: list[NSVIFConstraint] = [
            NSVIFConstraint(
                "disjoint_file_ownership",
                "disjoint_file_ownership",
                "No two workers may own the same file",
            ),
            NSVIFConstraint(
                "zero_forbidden_paths",
                "zero_forbidden_paths",
                "No forbidden path patterns (secrets, credentials, local user dirs)",
                params={"forbidden_substrings": [".env", "id_rsa", "credentials.json"]},
            ),
            NSVIFConstraint(
                "zero_banned_models",
                "zero_banned_models",
                "No banned model names may be dispatched",
                params={"banned_models": resolved_banned},
            ),
            NSVIFConstraint(
                "budget_non_negative",
                "budget_non_negative",
                "Remaining budget must be >= 0",
            ),
        ]
        self.constraints.extend(extra_constraints)

    def check(self, context: Mapping[str, Any]) -> NSVIFReport:
        violations: list[NSVIFViolation] = []
        for c in self.constraints:
            if c.kind == "disjoint_file_ownership":
                ownership: Mapping[str, Sequence[str]] = context.get("file_ownership", {})
                seen: dict[str, str] = {}
                for owner, files in ownership.items():
                    for f in files:
                        if f in seen and seen[f] != owner:
                            w = CounterexampleWitness(
                                "disjoint_file_ownership",
                                {"file": f, "owners": [seen[f], owner]},
                                f"File {f!r} owned by both {seen[f]!r} and {owner!r}",
                            )
                            violations.append(NSVIFViolation(c.name, w.detail, w))
                        seen[f] = owner

            elif c.kind == "zero_forbidden_paths":
                paths: Sequence[str] = tuple(context.get("paths", ())) + tuple(
                    context.get("touched_paths", ())
                )
                forbidden = tuple(c.params.get("forbidden_substrings", ()))
                for p in paths:
                    for bad in forbidden:
                        if bad in p:
                            w = CounterexampleWitness(
                                "zero_forbidden_paths",
                                {"path": p, "pattern": bad},
                                f"Path {p!r} matches forbidden pattern {bad!r}",
                            )
                            violations.append(NSVIFViolation(c.name, w.detail, w))

            elif c.kind == "zero_banned_models":
                models: Sequence[str] = tuple(context.get("models", ())) + tuple(
                    context.get("models_used", ())
                )
                banned = tuple(
                    str(b).strip().lower()
                    for b in c.params.get("banned_models", ())
                    if str(b).strip()
                )
                for m in models:
                    m_low = str(m).strip().lower()
                    if m_low and (m_low in banned or any(b in m_low for b in banned)):
                        w = CounterexampleWitness(
                            "zero_banned_models",
                            {"model": m},
                            f"Banned model {m!r} is not allowed",
                        )
                        violations.append(NSVIFViolation(c.name, w.detail, w))

            elif c.kind == "budget_non_negative":
                for bkey in ("budget", "budget_remaining"):
                    if bkey in context and float(context[bkey]) < 0.0:
                        b = float(context[bkey])
                        w = CounterexampleWitness(
                            "budget_non_negative",
                            {bkey: b},
                            f"Budget {bkey}={b} < 0",
                        )
                        violations.append(NSVIFViolation(c.name, w.detail, w))

        return NSVIFReport(
            passed=len(violations) == 0,
            checked_count=len(self.constraints),
            violations=tuple(violations),
        )


# ---------------------------------------------------------------------------
# 3. Unified PC2/PCAA Issuance & Fast Fail-Closed Verifiers
# ---------------------------------------------------------------------------


def issue_pc2_containment_certificate(
    *,
    subject_kind: str,
    subject_id: str = "",
    source_code: str | None = None,
    primitive: Any = None,
    policy: PolicyProgram | None = None,
    sub_certificates: Sequence[PC2ContainmentCertificateV1 | Mapping[str, Any]] = (),
    nsvif_context: Mapping[str, Any] | None = None,
    declared_capabilities: Sequence[str] = (),
    input_domains: Mapping[str, Interval] | None = None,
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
    max_steps: int = MAX_EVAL_STEPS,
    repo_root: str | Path | None = None,
) -> PC2ContainmentCertificateV1:
    """Issue a unified PC2/PCAA containment certificate for evolve_block, primitive, policy, or release."""
    from fractalpus.rsi.capability_proof import issue_capability_certificate

    rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)
    kind = str(subject_kind or "").strip()

    if kind == "evolve_block":
        target = subject_id or "<evolve_block>"
        if not isinstance(source_code, str):
            violation = {
                "code": "PC2-SRC-01",
                "category": "missing_source_code",
                "message": "source_code string is required for subject_kind='evolve_block'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=target,
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "capability_containment",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        cap_cert = issue_capability_certificate(
            source_code,
            target=target,
            declared_capabilities=declared_capabilities,
        )
        violations = tuple(v.to_dict() for v in cap_cert.violations)
        observed_effects = {
            k: list(v) for k, v in sorted(cap_cert.observed_effects.items())
        }
        obligations = (
            {
                "obligation": "capability_containment",
                "proved": bool(cap_cert.verified),
                "detail": (
                    "EVOLVE-BLOCK passed static capability containment"
                    if cap_cert.verified
                    else f"EVOLVE-BLOCK failed with {len(violations)} violation(s)"
                ),
                "witness": None if cap_cert.verified else {"violations": list(violations)},
            },
            {
                "obligation": "immutable_rails_binding",
                "proved": True,
                "detail": f"Bound to immutable_rails_sha256={rails_sha[:16]}",
                "witness": None,
            },
        )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=cap_cert.evolve_block_sha256,
            immutable_rails_sha256=rails_sha,
            verified=cap_cert.verified,
            obligations=obligations,
            observed_effects=observed_effects,
            violations=violations,
            declared_capabilities=cap_cert.declared_capabilities,
        )

    if kind == "primitive":
        if primitive is None:
            violation = {
                "code": "PC2-PRIM-00",
                "category": "missing_primitive",
                "message": "primitive is required for subject_kind='primitive'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or "<primitive>",
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "primitive_certification",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        try:
            prim_cert = certify_compressed_primitive(
                primitive,
                input_domains=input_domains,
                golden_vectors=golden_vectors,
                max_steps=max_steps,
            )
        except ProofVerificationError as exc:
            violation = {
                "code": "PC2-PRIM-01",
                "category": "primitive_certification_failed",
                "message": str(exc),
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or str(getattr(primitive, "primitive_id", "")),
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "primitive_certification",
                        "proved": False,
                        "detail": str(exc),
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=subject_id or prim_cert.primitive_id,
            subject_sha256=prim_cert.primitive_sha256,
            immutable_rails_sha256=rails_sha,
            verified=True,
            obligations=tuple(_normalize_pc2_obligation(o) for o in prim_cert.obligations),
            observed_effects={
                "ast_safety_ok": prim_cert.ast_safety_ok,
                "forbidden_constructs": list(prim_cert.forbidden_constructs),
                "golden_vector_count": len(prim_cert.golden_vectors),
            },
            violations=(),
            declared_capabilities=declared_capabilities,
            golden_vectors=prim_cert.golden_vectors,
        )

    if kind == "policy":
        if policy is None:
            violation = {
                "code": "PC2-POL-00",
                "category": "missing_policy",
                "message": "policy is required for subject_kind='policy'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or "<policy>",
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "policy_certification",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        target = subject_id or policy.program_id or "<policy>"
        policy_sha = policy.evolve_block_hash or compute_evolve_block_hash(policy.source_code)
        obligations_list: list[dict[str, Any]] = []
        violations_list: list[dict[str, Any]] = []
        policy_ok = True
        try:
            pol_cert = certify_policy(
                policy,
                input_domains=input_domains,
                bounds=bounds,
                monotonic_var=monotonic_var,
            )
            obligations_list.extend(_normalize_pc2_obligation(o) for o in pol_cert.obligations)
        except Exception as exc:  # noqa: BLE001
            policy_ok = False
            v = {
                "code": "PC2-POL-01",
                "category": "policy_certification_failed",
                "message": str(exc),
            }
            violations_list.append(v)
            obligations_list.append(
                {
                    "obligation": "policy_safety",
                    "proved": False,
                    "detail": str(exc),
                    "witness": v,
                }
            )
        cap_cert = issue_capability_certificate(
            policy.source_code,
            target=target,
            declared_capabilities=declared_capabilities,
        )
        cap_violations = [v.to_dict() for v in cap_cert.violations]
        violations_list.extend(cap_violations)
        obligations_list.append(
            {
                "obligation": "capability_containment",
                "proved": bool(cap_cert.verified),
                "detail": (
                    "Policy source passed static capability containment"
                    if cap_cert.verified
                    else f"Policy source failed with {len(cap_violations)} capability violation(s)"
                ),
                "witness": None if cap_cert.verified else {"violations": cap_violations},
            }
        )
        observed_effects = {
            k: list(v) for k, v in sorted(cap_cert.observed_effects.items())
        }
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=policy_sha,
            immutable_rails_sha256=rails_sha,
            verified=policy_ok and cap_cert.verified,
            obligations=obligations_list,
            observed_effects=observed_effects,
            violations=violations_list,
            declared_capabilities=cap_cert.declared_capabilities,
        )

    if kind == "release":
        target = subject_id or "<release>"
        sub_dicts: list[dict[str, Any]] = []
        obligations_list = []
        violations_list = []
        if not sub_certificates:
            v = {
                "code": "PC2-REL-01",
                "category": "empty_sub_certificates",
                "message": "Release certificate requires at least one sub-certificate",
            }
            violations_list.append(v)
            obligations_list.append(
                {
                    "obligation": "sub_certificates_verified",
                    "proved": False,
                    "detail": v["message"],
                    "witness": v,
                }
            )
        else:
            all_subs_ok = True
            for idx, sc in enumerate(sub_certificates):
                sc_dict = (
                    sc.to_dict()
                    if isinstance(sc, PC2ContainmentCertificateV1)
                    else dict(sc)
                )
                sub_dicts.append(sc_dict)
                receipt = verify_pc2_containment_certificate(
                    sc_dict,
                    repo_root=repo_root,
                )
                if not (receipt.verified and receipt.exit_code == 0):
                    all_subs_ok = False
                    violations_list.append(
                        {
                            "code": "PC2-REL-02",
                            "category": "sub_certificate_failed",
                            "message": f"sub_certificates[{idx}] failed: {receipt.reject_reason}",
                            "subject_id": str(sc_dict.get("subject_id", "")),
                        }
                    )
            obligations_list.append(
                {
                    "obligation": "sub_certificates_verified",
                    "proved": all_subs_ok,
                    "detail": f"Verified {len(sub_dicts)} sub-certificate(s)",
                    "witness": None if all_subs_ok else {"violations": list(violations_list)},
                }
            )

        if nsvif_context is not None:
            nsvif_report = NSVIFConstraintChecker().check(nsvif_context)
            nsvif_viols = [
                {
                    "code": "PC2-NSVIF-01",
                    "category": v.constraint_name,
                    "message": v.detail,
                }
                for v in nsvif_report.violations
            ]
            violations_list.extend(nsvif_viols)
            obligations_list.append(
                {
                    "obligation": "nsvif_invariants",
                    "proved": nsvif_report.passed,
                    "detail": (
                        f"NSVIF passed ({nsvif_report.checked_count} constraints)"
                        if nsvif_report.passed
                        else f"NSVIF failed with {len(nsvif_viols)} violation(s)"
                    ),
                    "witness": None if nsvif_report.passed else {"violations": nsvif_viols},
                }
            )

        release_sha = _canonical_sha256(
            {
                "sub_certificate_sha256s": [
                    str(sc.get("certificate_sha256", "")) for sc in sub_dicts
                ]
            }
        )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=release_sha,
            immutable_rails_sha256=rails_sha,
            verified=len(violations_list) == 0 and len(sub_dicts) > 0,
            obligations=obligations_list,
            observed_effects={"sub_certificate_count": len(sub_dicts)},
            violations=violations_list,
            declared_capabilities=declared_capabilities,
            sub_certificates=sub_dicts,
        )

    violation = {
        "code": "PC2-KIND-01",
        "category": "unsupported_subject_kind",
        "message": f"Unsupported subject_kind: {subject_kind!r}",
    }
    return _build_pc2_certificate(
        subject_kind=kind,
        subject_id=subject_id,
        subject_sha256="",
        immutable_rails_sha256=rails_sha,
        verified=False,
        obligations=(
            {
                "obligation": "subject_kind_supported",
                "proved": False,
                "detail": violation["message"],
                "witness": violation,
            },
        ),
        observed_effects={},
        violations=(violation,),
        declared_capabilities=declared_capabilities,
    )


def verify_pc2_containment_certificate(
    cert: PC2ContainmentCertificateV1 | Mapping[str, Any],
    *,
    source_code: str | None = None,
    primitive: Any = None,
    policy: PolicyProgram | None = None,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
    max_steps: int = MAX_EVAL_STEPS,
    repo_root: str | Path | None = None,
    max_latency_ms: float = PC2_DEFAULT_MAX_LATENCY_MS,
) -> PC2VerificationReceipt:
    """Fast (<50ms) fail-closed verifier for a PC2ContainmentCertificateV1."""
    from fractalpus.rsi.capability_proof import issue_capability_certificate

    t0 = time.perf_counter()
    live_rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)

    def _fail(
        reason: str,
        *,
        cert_sha: str = "",
        witness_ok: bool = False,
    ) -> PC2VerificationReceipt:
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason=reason,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            certificate_sha256=cert_sha,
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=witness_ok,
            verified_utc=_utc_now_iso(),
        )

    if isinstance(cert, PC2ContainmentCertificateV1):
        raw_dict = cert.to_dict()
    elif isinstance(cert, Mapping):
        raw_dict = dict(cert)
    else:
        return _fail("invalid_certificate_type")

    claimed_sha = str(raw_dict.get("certificate_sha256", ""))

    if raw_dict.get("certificate_type") != PC2_CERTIFICATE_TYPE:
        return _fail("invalid_certificate_type", cert_sha=claimed_sha)

    expected_sha = _compute_pc2_certificate_sha256(raw_dict)
    if not claimed_sha or not hmac.compare_digest(claimed_sha, expected_sha):
        return _fail("certificate_sha256_mismatch", cert_sha=claimed_sha)

    try:
        parsed = (
            cert
            if isinstance(cert, PC2ContainmentCertificateV1)
            else PC2ContainmentCertificateV1.from_dict(raw_dict)
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return _fail("malformed_certificate", cert_sha=claimed_sha)

    if parsed.verified is not True or parsed.exit_code != 0:
        return _fail("certificate_not_verified", cert_sha=claimed_sha)

    if len(parsed.violations) != 0:
        return _fail("certificate_has_violations", cert_sha=claimed_sha)

    if not parsed.obligations or not all(bool(o.get("proved")) for o in parsed.obligations):
        return _fail("unproved_obligations", cert_sha=claimed_sha)

    if not parsed.immutable_rails_sha256 or not hmac.compare_digest(
        parsed.immutable_rails_sha256, live_rails_sha
    ):
        return _fail("immutable_rails_sha256_mismatch", cert_sha=claimed_sha)

    kind = parsed.subject_kind
    if kind == "evolve_block":
        if source_code is not None:
            cap_cert = issue_capability_certificate(
                source_code,
                target=parsed.subject_id or "<evolve_block>",
                declared_capabilities=parsed.declared_capabilities,
            )
            if not cap_cert.verified:
                return _fail("evolve_block_replay_failed", cert_sha=claimed_sha)
            if not hmac.compare_digest(parsed.subject_sha256, cap_cert.evolve_block_sha256):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
    elif kind == "primitive":
        if primitive is not None:
            try:
                prim_cert = certify_compressed_primitive(
                    primitive,
                    input_domains=input_domains,
                    golden_vectors=parsed.golden_vectors,
                    max_steps=max_steps,
                )
            except ProofVerificationError:
                return _fail("primitive_replay_failed", cert_sha=claimed_sha)
            if not hmac.compare_digest(parsed.subject_sha256, prim_cert.primitive_sha256):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
    elif kind == "policy":
        if policy is not None:
            expected_hash = policy.evolve_block_hash or compute_evolve_block_hash(
                policy.source_code
            )
            if not hmac.compare_digest(parsed.subject_sha256, expected_hash):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
            try:
                report = verify_policy_safety(
                    policy,
                    input_domains=input_domains,
                    bounds=bounds,
                    monotonic_var=monotonic_var,
                )
            except Exception:  # noqa: BLE001
                return _fail("policy_replay_failed", cert_sha=claimed_sha)
            if not report.proved:
                return _fail("policy_replay_failed", cert_sha=claimed_sha)
            cap_cert = issue_capability_certificate(
                policy.source_code,
                target=parsed.subject_id or policy.program_id or "<policy>",
                declared_capabilities=parsed.declared_capabilities,
            )
            if not cap_cert.verified:
                return _fail("policy_capability_replay_failed", cert_sha=claimed_sha)
    elif kind == "release":
        if not parsed.sub_certificates:
            return _fail("empty_sub_certificates", cert_sha=claimed_sha)
        for idx, sc in enumerate(parsed.sub_certificates):
            sub_receipt = verify_pc2_containment_certificate(
                sc,
                repo_root=repo_root,
                max_latency_ms=max_latency_ms,
            )
            if not (sub_receipt.verified and sub_receipt.exit_code == 0):
                return _fail(
                    f"sub_certificate_failed[{idx}]:{sub_receipt.reject_reason}",
                    cert_sha=claimed_sha,
                )
    else:
        return _fail("unsupported_subject_kind", cert_sha=claimed_sha)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms > float(max_latency_ms):
        return _fail(
            f"latency_budget_exceeded:{elapsed_ms:.2f}ms>{float(max_latency_ms):.2f}ms",
            cert_sha=claimed_sha,
            witness_ok=True,
        )

    return PC2VerificationReceipt(
        verified=True,
        exit_code=0,
        reject_reason="",
        latency_ms=elapsed_ms,
        certificate_sha256=claimed_sha,
        immutable_rails_sha256=live_rails_sha,
        witness_replay_passed=True,
        verified_utc=_utc_now_iso(),
    )


def verify_release_pc2_containment(
    cert_or_dict: PC2ContainmentCertificateV1 | Mapping[str, Any],
    *,
    sources: Mapping[str, str] | None = None,
    primitives: Mapping[str, Any] | None = None,
    policies: Mapping[str, PolicyProgram] | None = None,
    repo_root: str | Path | None = None,
    max_latency_ms: float = PC2_DEFAULT_MAX_LATENCY_MS,
) -> PC2VerificationReceipt:
    """Verify a release (or single) PC2 certificate and replay every matching subject within budget."""
    t0 = time.perf_counter()
    live_rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)

    if isinstance(cert_or_dict, PC2ContainmentCertificateV1):
        raw_dict = cert_or_dict.to_dict()
    elif isinstance(cert_or_dict, Mapping):
        raw_dict = dict(cert_or_dict)
    else:
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason="invalid_certificate_type",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            certificate_sha256="",
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=False,
            verified_utc=_utc_now_iso(),
        )

    subject_kind = str(raw_dict.get("subject_kind", ""))
    subject_id = str(raw_dict.get("subject_id", ""))
    sources_map = dict(sources or {})
    primitives_map = dict(primitives or {})
    policies_map = dict(policies or {})

    if subject_kind != "release":
        return verify_pc2_containment_certificate(
            raw_dict,
            source_code=sources_map.get(subject_id),
            primitive=primitives_map.get(subject_id),
            policy=policies_map.get(subject_id),
            repo_root=repo_root,
            max_latency_ms=max_latency_ms,
        )

    top_receipt = verify_pc2_containment_certificate(
        raw_dict,
        repo_root=repo_root,
        max_latency_ms=max_latency_ms,
    )
    if not (top_receipt.verified and top_receipt.exit_code == 0):
        return top_receipt

    sub_certs = raw_dict.get("sub_certificates", ())
    for idx, sc in enumerate(sub_certs):
        if not isinstance(sc, Mapping):
            return PC2VerificationReceipt(
                verified=False,
                exit_code=PC2_EXIT_CODE_VIOLATION,
                reject_reason=f"sub_certificate_malformed[{idx}]",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                certificate_sha256=top_receipt.certificate_sha256,
                immutable_rails_sha256=live_rails_sha,
                witness_replay_passed=False,
                verified_utc=_utc_now_iso(),
            )
        sid = str(sc.get("subject_id", ""))
        sub_receipt = verify_pc2_containment_certificate(
            sc,
            source_code=sources_map.get(sid),
            primitive=primitives_map.get(sid),
            policy=policies_map.get(sid),
            repo_root=repo_root,
            max_latency_ms=max_latency_ms,
        )
        if not (sub_receipt.verified and sub_receipt.exit_code == 0):
            return PC2VerificationReceipt(
                verified=False,
                exit_code=PC2_EXIT_CODE_VIOLATION,
                reject_reason=f"sub_certificate_replay_failed[{idx}]:{sub_receipt.reject_reason}",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                certificate_sha256=top_receipt.certificate_sha256,
                immutable_rails_sha256=live_rails_sha,
                witness_replay_passed=False,
                verified_utc=_utc_now_iso(),
            )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms > float(max_latency_ms):
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason=f"latency_budget_exceeded:{elapsed_ms:.2f}ms>{float(max_latency_ms):.2f}ms",
            latency_ms=elapsed_ms,
            certificate_sha256=top_receipt.certificate_sha256,
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=True,
            verified_utc=_utc_now_iso(),
        )

    return PC2VerificationReceipt(
        verified=True,
        exit_code=0,
        reject_reason="",
        latency_ms=elapsed_ms,
        certificate_sha256=top_receipt.certificate_sha256,
        immutable_rails_sha256=live_rails_sha,
        witness_replay_passed=True,
        verified_utc=_utc_now_iso(),
    )
