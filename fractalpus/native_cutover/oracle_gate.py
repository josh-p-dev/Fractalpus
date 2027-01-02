"""Blood-native M3 NativeParetoOracle cutover gate & cryptographic receipts.

Thin Strangler-Fig facade over domain-cohesive cells in
``fractalpus.native_cutover.oracle_cells``. Preserves 100% public and internal
re-export parity for all existing callers and tests.
"""
from __future__ import annotations

import hmac
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.circuit_breaker import (
    discover_cutover_oracle_s0_binary,
)
from fractalpus.native_cutover.oracle_cells.autopilot_adapter import (
    BloodAutopilotParetoAdapter,
    _autopilot_fixtures,
    _normalize_autopilot_action_class,
    inspect_autopilot_formal_proofs,
)
from fractalpus.native_cutover.oracle_cells.common import (
    _AUTOPILOT_FIXED_NOW,
    _BLOOD_EXE_NAME,
    _EXE_SUFFIX,
    _STATUS_VOLATILE_KEYS,
    _TARGET_BUILD_SPECS,
    _VALID_HOOK_DECISIONS,
    DEFAULT_E_VALUE_THRESHOLD,
    HOOKS_BUCKET_A_VECTOR_COUNT,
    NATIVE_TARGETS,
    SCHEMA_VERSION,
    EvalConfig,
    GateThresholds,
    NativeParetoOracle,
    NativeParetoVerdict,
    NativeSubsystemSpec,
    NormalizedOutcome,
    ParityVector,
    _canonical_json,
    _reject_json_constant,
    _sha256_canonical,
    _sha256_file,
    _utc_now_iso,
    attest_native_pareto_verdict,
    verify_native_pareto_verdict,
)
from fractalpus.native_cutover.oracle_cells.compiler import (
    _candidate_blood_paths,
    _first_existing_file,
    _ops_config_candidates,
    _prune_and_remove_db,
    compile_native_target,
    discover_blood_compiler,
)
from fractalpus.native_cutover.oracle_cells.hooks_adapter import (
    _PARITY_FORBIDDEN_PATH_PATTERNS,
    _RAW_HOOKS_BUCKET_A_VECTORS,
    _SYN_AIZA,
    _SYN_GH_PAT,
    _SYN_GHO,
    _SYN_GHP,
    _SYN_HF,
    _SYN_RSA_HDR,
    _SYN_SK,
    _SYN_SK_ANT,
    _SYN_SK_PROJ,
    _SYN_SSH_HDR,
    _SYN_WIN_DEMO_CREDS,
    _SYN_WIN_DST,
    _SYN_WIN_README,
    _SYN_WIN_REPO,
    _SYN_WIN_REPO_BS,
    _SYN_WIN_ROOT,
    _SYN_WIN_SAFE_TXT,
    _SYN_WIN_SRC,
    _SYN_WIN_TEMP,
    _SYN_WIN_WT,
    BloodHooksParetoAdapter,
    _ag_payload,
    _cmd_payload,
    _file_payload,
)
from fractalpus.native_cutover.oracle_cells.parity_s0 import (
    ParityDiffReceipt,
    evaluate_shadow_parity_s0,
)
from fractalpus.native_cutover.oracle_cells.receipts import (
    _ORACLE_GATE_ACTIVATION_MECHANISM,
    _ORACLE_GATE_CONSUMER_ID,
    _ORACLE_GATE_EVENT,
    _ORACLE_GATE_EVENT_RECEIPT_WRITTEN,
    _ORACLE_GATE_EVENT_VERIFIED,
    _ORACLE_GATE_ORGAN_ID,
    _ORACLE_GATE_SURFACE,
    CutoverGateSummary,
    TargetGateReport,
    _emit_oracle_gate_decision_effect,
)
from fractalpus.native_cutover.oracle_cells.status_adapter import (
    BloodBusCommsParetoAdapter,
    BloodStatusParetoAdapter,
    _status_fixtures,
    _strip_status_volatiles,
)

__all__ = (
    "DEFAULT_E_VALUE_THRESHOLD",
    "HOOKS_BUCKET_A_VECTOR_COUNT",
    "NATIVE_TARGETS",
    "SCHEMA_VERSION",
    "BloodAutopilotParetoAdapter",
    "BloodBusCommsParetoAdapter",
    "BloodHooksParetoAdapter",
    "BloodStatusParetoAdapter",
    "CutoverGateSummary",
    "OracleCutoverGate",
    "ParityDiffReceipt",
    "TargetGateReport",
    "compile_native_target",
    "discover_blood_compiler",
    "discover_cutover_oracle_s0_binary",
    "evaluate_shadow_parity_s0",
    "inspect_autopilot_formal_proofs",
)

# Keep re-exported internal helper names referenced for ruff F401 hygiene while
# preserving 100% monkeypatch/import compatibility with pre-strangler callers.
_INTERNAL_REEXPORTS = (
    EvalConfig,
    GateThresholds,
    NativeParetoOracle,
    NativeParetoVerdict,
    NativeSubsystemSpec,
    NormalizedOutcome,
    ParityVector,
    _AUTOPILOT_FIXED_NOW,
    _BLOOD_EXE_NAME,
    _EXE_SUFFIX,
    _ORACLE_GATE_ACTIVATION_MECHANISM,
    _ORACLE_GATE_CONSUMER_ID,
    _ORACLE_GATE_EVENT,
    _ORACLE_GATE_ORGAN_ID,
    _ORACLE_GATE_SURFACE,
    _PARITY_FORBIDDEN_PATH_PATTERNS,
    _RAW_HOOKS_BUCKET_A_VECTORS,
    _STATUS_VOLATILE_KEYS,
    _SYN_AIZA,
    _SYN_GHO,
    _SYN_GHP,
    _SYN_GH_PAT,
    _SYN_HF,
    _SYN_RSA_HDR,
    _SYN_SK,
    _SYN_SK_ANT,
    _SYN_SK_PROJ,
    _SYN_SSH_HDR,
    _SYN_WIN_DEMO_CREDS,
    _SYN_WIN_DST,
    _SYN_WIN_README,
    _SYN_WIN_REPO,
    _SYN_WIN_REPO_BS,
    _SYN_WIN_ROOT,
    _SYN_WIN_SAFE_TXT,
    _SYN_WIN_SRC,
    _SYN_WIN_TEMP,
    _SYN_WIN_WT,
    _TARGET_BUILD_SPECS,
    _VALID_HOOK_DECISIONS,
    _ag_payload,
    _autopilot_fixtures,
    _candidate_blood_paths,
    _canonical_json,
    _cmd_payload,
    _file_payload,
    _first_existing_file,
    _normalize_autopilot_action_class,
    _ops_config_candidates,
    _prune_and_remove_db,
    _reject_json_constant,
    _status_fixtures,
    _strip_status_volatiles,
)


class OracleCutoverGate:
    """Fail-closed NativeParetoOracle cutover gate for Blood M3 binaries."""

    def __init__(
        self,
        repo_root: Path,
        *,
        oracle: NativeParetoOracle | None = None,
        e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.oracle = oracle or NativeParetoOracle()
        self.e_value_threshold = float(e_value_threshold)
        self._adapters: dict[str, NativeSubsystemSpec] = {
            "hooks": BloodHooksParetoAdapter(),
            "bus_comms": BloodBusCommsParetoAdapter(),
            "status": BloodStatusParetoAdapter(),
            "autopilot": BloodAutopilotParetoAdapter(),
        }

    def get_adapter(self, target: str) -> NativeSubsystemSpec:
        if target not in self._adapters:
            raise KeyError(
                f"Unknown native target {target!r}; available: {', '.join(self._adapters)}"
            )
        return self._adapters[target]

    def evaluate_target(
        self,
        target: str,
        candidate_exe: Path | str,
        *,
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
        signing_key: bytes | str | None = None,
        warmup_runs: int | None = None,
        measured_runs: int | None = None,
        limit: int | None = None,
        check_formal_proofs: bool = False,
    ) -> TargetGateReport:
        adapter = self.get_adapter(target)
        exe_path = Path(candidate_exe).resolve()
        if not exe_path.is_file():
            raise FileNotFoundError(
                f"Candidate executable for {target!r} not found: {exe_path}"
            )
        binary_sha = _sha256_file(exe_path)

        config = EvalConfig(
            repo_root=self.repo_root,
            candidate_exe=exe_path,
            release_tag=release_tag,
            commit_sha=commit_sha,
            warmup_runs=warmup_runs,
            measured_runs=measured_runs,
            limit=limit,
        )
        verdict: NativeParetoVerdict = self.oracle.evaluate(adapter, config)
        if signing_key is not None:
            verdict = attest_native_pareto_verdict(verdict, signing_key)

        formal_proofs: dict[str, Any] | None = None
        if target == "autopilot" and check_formal_proofs:
            formal_proofs = inspect_autopilot_formal_proofs(
                self.repo_root, run_blood_test=False
            )

        total_vectors = len(adapter.load_vectors(self.repo_root))
        reasons = list(verdict.reasons)
        promoted = (
            verdict.verdict == "PROMOTE"
            and verdict.pareto_dominates is True
            and verdict.parity.exact_match is True
            and verdict.parity.total > 0
            and verdict.e_value >= self.e_value_threshold
        )
        is_partial = (limit is not None and limit < total_vectors) or (
            verdict.parity.total < total_vectors
        )
        if is_partial:
            promoted = False
            if "partial_vector_coverage" not in reasons:
                reasons.append("partial_vector_coverage")
        if verdict.e_value < self.e_value_threshold and "e_value_below_threshold" not in reasons:
            reasons.append("e_value_below_threshold")
        if formal_proofs is not None and not formal_proofs.get("ok", False):
            promoted = False
            reasons.append("formal_proofs_failed")

        report = TargetGateReport(
            target=target,
            candidate_path=exe_path.name,
            binary_sha256=binary_sha,
            verdict="PROMOTE" if promoted else "REJECT",
            promoted=promoted,
            pareto_dominates=verdict.pareto_dominates,
            parity_passed=verdict.parity.passed,
            parity_total=verdict.parity.total,
            parity_rate=verdict.parity.parity_rate,
            parity_exact_match=verdict.parity.exact_match,
            python_p50_ms=verdict.python_profile.p50_ms,
            native_p50_ms=verdict.native_profile.p50_ms,
            speedup_p50=verdict.speedup_p50,
            e_value=verdict.e_value,
            e_value_threshold=self.e_value_threshold,
            gate_decision=verdict.gate_decision,
            receipt_sha256=verdict.receipt_sha256,
            reasons=tuple(reasons),
            verdict_dict=verdict.to_dict(),
            formal_proofs=formal_proofs,
            expected_vectors=total_vectors,
            partial_coverage=is_partial,
            limit=limit,
            passed_vectors=verdict.parity.passed,
            parity_mismatches=max(0, verdict.parity.total - verdict.parity.passed),
        )
        _emit_oracle_gate_decision_effect(
            effective=promoted,
            before=f"candidate_unevaluated:{target}",
            after=f"verdict:{'PROMOTE' if promoted else 'REJECT'}:{target}",
            receipt_id=verdict.receipt_sha256 or f"eval:{target}",
            detail={
                "subject": target,
                "verdict": report.verdict,
                "promoted": promoted,
                "parity_passed": report.parity_passed,
                "parity_total": report.parity_total,
            },
        )
        return report

    def evaluate_all(
        self,
        binaries: Mapping[str, Path | str],
        *,
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
        signing_key: bytes | str | None = None,
        warmup_runs: int | None = None,
        measured_runs: int | None = None,
        limit: int | None = None,
        check_formal_proofs: bool = False,
    ) -> CutoverGateSummary:
        if not binaries:
            summary = CutoverGateSummary(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                commit_sha=commit_sha,
                evaluated_utc=_utc_now_iso(),
                promoted=False,
                e_value_threshold=self.e_value_threshold,
                reasons=("no_targets_provided",),
                targets={},
                binary_hashes={},
            )
            _emit_oracle_gate_decision_effect(
                effective=False,
                before="candidates_unevaluated",
                after="summary:REJECT:count=0",
                receipt_id=summary.receipt_sha256,
                detail={
                    "subjects": [],
                    "promoted": False,
                    "count": 0,
                    "reasons": list(summary.reasons),
                },
            )
            return summary

        reports: dict[str, TargetGateReport] = {}
        binary_hashes: dict[str, str] = {}
        reasons: list[str] = []

        for target, exe in binaries.items():
            report = self.evaluate_target(
                target,
                exe,
                release_tag=release_tag,
                commit_sha=commit_sha,
                signing_key=signing_key,
                warmup_runs=warmup_runs,
                measured_runs=measured_runs,
                limit=limit,
                check_formal_proofs=check_formal_proofs,
            )
            reports[target] = report
            binary_hashes[target] = report.binary_sha256
            if not (
                report.promoted
                and report.verdict == "PROMOTE"
                and report.pareto_dominates is True
                and report.parity_exact_match is True
                and report.parity_total > 0
                and report.e_value >= self.e_value_threshold
            ):
                reasons.append(f"{target}_rejected")

        promoted = bool(reports) and all(
            r.promoted
            and r.verdict == "PROMOTE"
            and r.pareto_dominates is True
            and r.parity_exact_match is True
            and r.parity_total > 0
            and r.e_value >= self.e_value_threshold
            for r in reports.values()
        )
        final_reasons = tuple(reasons) if reasons else ("all_targets_promoted",)
        summary = CutoverGateSummary(
            schema_version=SCHEMA_VERSION,
            release_tag=release_tag,
            commit_sha=commit_sha,
            evaluated_utc=_utc_now_iso(),
            promoted=promoted,
            e_value_threshold=self.e_value_threshold,
            reasons=final_reasons,
            targets=reports,
            binary_hashes=binary_hashes,
        )
        _emit_oracle_gate_decision_effect(
            effective=promoted,
            before="candidates_unevaluated",
            after=f"summary:{'PROMOTE' if promoted else 'REJECT'}:count={len(reports)}",
            receipt_id=summary.receipt_sha256,
            detail={
                "subjects": sorted(reports.keys()),
                "promoted": promoted,
                "count": len(reports),
                "reasons": list(final_reasons),
            },
        )
        return summary

    def write_verdict_receipt(
        self, summary: CutoverGateSummary, path: Path | str
    ) -> Path:
        dest = Path(path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(summary.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent), prefix=".verdict_", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp_path, dest)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _emit_oracle_gate_decision_effect(
            effective=True,
            before="receipt_unwritten",
            after=f"receipt_written:{dest.name}",
            receipt_id=summary.receipt_sha256,
            event=_ORACLE_GATE_EVENT_RECEIPT_WRITTEN,
            detail={
                "receipt_file": dest.name,
                "promoted": bool(summary.promoted),
            },
        )
        return dest

    def load_and_verify_verdict_receipt(
        self,
        path: Path | str,
        *,
        expected_binary_hashes: Mapping[str, str] | None = None,
        signing_key: bytes | str | None = None,
    ) -> dict[str, Any]:
        receipt_path = Path(path)

        def _finish(res: dict[str, Any]) -> dict[str, Any]:
            ok = bool(res.get("ok"))
            reason = str(res.get("reason") or "")
            claimed = str(res.get("receipt_sha256") or "")
            _emit_oracle_gate_decision_effect(
                effective=ok,
                before="receipt_unverified",
                after=f"receipt:{'ok' if ok else reason}",
                receipt_id=claimed or f"receipt_check:{reason}",
                event=_ORACLE_GATE_EVENT_VERIFIED,
                detail={
                    "receipt_file": receipt_path.name,
                    "ok": ok,
                    "reason": reason,
                    "promoted": bool(res.get("promoted", False)),
                },
            )
            return res

        if not receipt_path.is_file():
            return _finish(
                {
                    "ok": False,
                    "reason": "receipt_not_found",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )
        try:
            raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _finish(
                {
                    "ok": False,
                    "reason": f"invalid_json:{exc}",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )
        if not isinstance(raw, dict):
            return _finish(
                {
                    "ok": False,
                    "reason": "non_object_receipt",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )

        claimed_sha = str(raw.get("receipt_sha256", ""))
        canonical = {k: v for k, v in raw.items() if k != "receipt_sha256"}
        expected_sha = _sha256_canonical(canonical)
        if not (claimed_sha and hmac.compare_digest(claimed_sha, expected_sha)):
            return _finish(
                {
                    "ok": False,
                    "reason": "receipt_sha256_mismatch",
                    "promoted": False,
                    "receipt_sha256": claimed_sha,
                    "summary": None,
                }
            )

        if expected_binary_hashes is not None:
            actual_hashes = raw.get("binary_hashes")
            if not isinstance(actual_hashes, Mapping):
                return _finish(
                    {
                        "ok": False,
                        "reason": "missing_binary_hashes",
                        "promoted": False,
                        "receipt_sha256": claimed_sha,
                        "summary": None,
                    }
                )
            for target_name, exp_digest in expected_binary_hashes.items():
                got_digest = str(actual_hashes.get(target_name, ""))
                if not (
                    got_digest
                    and hmac.compare_digest(got_digest, str(exp_digest))
                ):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"binary_hash_mismatch:{target_name}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )

        if signing_key is not None:
            raw_targets = raw.get("targets")
            if not isinstance(raw_targets, Mapping) or not raw_targets:
                return _finish(
                    {
                        "ok": False,
                        "reason": "missing_targets_for_signature_check",
                        "promoted": False,
                        "receipt_sha256": claimed_sha,
                        "summary": None,
                    }
                )
            for target_name, tdata in raw_targets.items():
                vdict = tdata.get("verdict_dict") if isinstance(tdata, Mapping) else None
                if not isinstance(vdict, Mapping):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"missing_verdict_dict:{target_name}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )
                vres = verify_native_pareto_verdict(vdict, signing_key)
                if not vres.get("ok"):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"signature_invalid:{target_name}:{vres.get('reason')}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )

        return _finish(
            {
                "ok": True,
                "reason": "ok",
                "promoted": bool(raw.get("promoted", False)),
                "receipt_sha256": claimed_sha,
                "summary": raw,
            }
        )

    def evaluate_shadow_parity(
        self,
        target: str,
        pairs: Sequence[Mapping[str, Any]],
        *,
        min_parity_rate: float = 1.0,
        max_mismatch_count: int = 0,
        binary_path: Path | str | None = None,
    ) -> ParityDiffReceipt:
        """Evaluate shadow parity pairs using the S0 native oracle with Python fallback."""
        return evaluate_shadow_parity_s0(
            target,
            pairs,
            min_parity_rate=min_parity_rate,
            max_mismatch_count=max_mismatch_count,
            binary_path=binary_path,
        )

    def evaluate_fallback_tripwire(
        self,
        target: str,
        pairs: Sequence[Mapping[str, Any]],
        *,
        min_parity_rate: float = 1.0,
        max_mismatch_count: int = 0,
        binary_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Evaluate whether shadow parity drift trips the native fallback tripwire."""
        receipt = self.evaluate_shadow_parity(
            target,
            pairs,
            min_parity_rate=min_parity_rate,
            max_mismatch_count=max_mismatch_count,
            binary_path=binary_path,
        )
        return {
            "triggered": receipt.fallback_triggered,
            "reason": receipt.tripwire_reason,
            "engine": receipt.engine,
            "receipt_sha256": receipt.receipt_sha256,
            "receipt": receipt.to_dict(),
        }

    def diagnose_drift_gate(
        self,
        drift_report: Mapping[str, Any],
        *,
        target: str = "hooks",
        breaker_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate drift/self-heal gate decision with explicit diagnostics.

        Offline-safe and deterministic: returns a SHA-256-attested decision
        payload (``noop_healthy``, ``allow_heal``, ``defer_backpressure``, or
        ``escalate_malformed``).
        """
        drifted = bool(drift_report.get("drifted", False))
        drift_types = [str(x) for x in (drift_report.get("drift_types") or ())]
        cb_state = str(
            (breaker_state or {}).get("state")
            or drift_report.get("breaker_state")
            or "CLOSED"
        ).upper()
        backpressure_active = cb_state == "OPEN"

        if not drifted:
            decision = "noop_healthy"
            ok = True
            diagnostic = "hooks_aligned_with_native_direct"
        elif backpressure_active:
            decision = "defer_backpressure"
            ok = False
            diagnostic = "circuit_breaker_open_backpressure_active"
        elif "malformed_json" in drift_types:
            decision = "escalate_malformed"
            ok = False
            diagnostic = "hooks_json_malformed_requires_template_or_manual_repair"
        else:
            decision = "allow_heal"
            ok = True
            diagnostic = f"eligible_for_atomic_self_heal:{','.join(drift_types) or 'mode_drift'}"

        payload: dict[str, Any] = {
            "ok": ok,
            "target": str(target),
            "decision": decision,
            "drifted": drifted,
            "drift_types": drift_types,
            "breaker_state": cb_state,
            "backpressure_active": backpressure_active,
            "diagnostic": diagnostic,
        }
        payload["receipt_sha256"] = _sha256_canonical(payload)
        return payload
