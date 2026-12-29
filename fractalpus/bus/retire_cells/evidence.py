"""Verified outcome evidence extraction for retiring conversations."""
from __future__ import annotations

import os
import pathlib
from typing import Any

from fractalpus.bus.retire_cells.common import _read_json_dict_safe
from fractalpus.bus.retire_cells.decision_effect import (
    _evaluate_retire_decision_effect,
    _extract_predicted_defect_prob,
)

def _extract_verified_outcome_evidence(
    card: dict[str, Any],
    ctx: dict[str, Any],
    rollback_flag: bool,
    *,
    conversation_id: str = "",
    slot: str = "",
) -> dict[str, Any]:
    """Strictly separate verified engineering outcomes from bare administrative retirement."""
    done_sentinel_data: dict[str, Any] | None = None
    expected_cid = str(
        conversation_id or ctx.get("conversation_id") or card.get("conversation_id") or ""
    ).strip()
    expected_slot = str(slot or ctx.get("slot") or card.get("slot") or "").strip()
    raw_done_path = ctx.get("done_sentinel") or card.get("done_sentinel")
    if isinstance(raw_done_path, (str, pathlib.Path)) and str(raw_done_path).strip():
        from fractalpus.bus_cells.packet_validate_cell import validate_json_packet

        done_path = pathlib.Path(raw_done_path)
        try:
            # Validation reads by path. Discard packets replaced during the two reads.
            before = done_path.stat()
            parsed_done = _read_json_dict_safe(done_path)
            if parsed_done and not validate_json_packet(
                done_path, "done", expected_cid=expected_cid, expected_slot=expected_slot
            ):
                after = done_path.stat()
                if (
                    os.path.samestat(before, after)
                    and before.st_size == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns
                ):
                    done_sentinel_data = parsed_done
        except (OSError, ValueError):
            # The validator also stats sibling cards and referenced deliverables.
            pass

    def _src_pr(src: dict[str, Any]) -> int | None:
        raw_pr = src.get("pr_number")
        if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) and raw_pr > 0:
            return raw_pr
        return None

    def _src_sha(src: dict[str, Any]) -> str:
        for sha_key in ("candidate_sha", "commit_sha"):
            raw_sha = src.get(sha_key)
            if isinstance(raw_sha, str) and raw_sha.strip():
                return raw_sha.strip()
        return ""

    source_entries: list[tuple[dict[str, Any], int | None, str]] = []
    for container in (ctx, done_sentinel_data, card):
        if not isinstance(container, dict):
            continue
        c_pr = _src_pr(container)
        c_sha = _src_sha(container)
        for nested_key in ("outcome_evidence", "verified_outcome"):
            nested = container.get(nested_key)
            if isinstance(nested, dict):
                n_pr = _src_pr(nested)
                n_sha = _src_sha(nested)
                # A conflicting child must never establish the primary artifact.
                if c_pr is not None and nested.get("pr_number") is not None and n_pr != c_pr:
                    continue
                if c_sha and (n_sha or nested.get("candidate_sha") is not None) and n_sha != c_sha:
                    continue
                eff_pr = n_pr if n_pr is not None else c_pr
                eff_sha = n_sha or c_sha
                source_entries.append((nested, eff_pr, eff_sha))
        source_entries.append((container, c_pr, c_sha))

    # Establish primary artifact identity from the highest-priority source that declares one.
    pr_number: int | None = None
    candidate_sha = ""
    for _src, s_pr, s_sha in source_entries:
        if s_pr is not None or s_sha:
            pr_number = s_pr
            candidate_sha = s_sha
            break

    # Filter sources to those compatible with the primary artifact identity.
    # When both primary and source declare an artifact identity, require at least ONE
    # shared matching identity field (pr_number or candidate_sha) and zero conflicts so
    # unrelated artifacts (e.g. candidate_sha="other" vs pr_number=123) cannot be combined.
    compatible_sources: list[dict[str, Any]] = []
    for src, s_pr, s_sha in source_entries:
        src_has_identity = s_pr is not None or bool(s_sha)
        primary_has_identity = pr_number is not None or bool(candidate_sha)
        if src_has_identity and primary_has_identity:
            if pr_number is not None and s_pr is not None and s_pr != pr_number:
                continue
            if candidate_sha and s_sha and s_sha != candidate_sha:
                continue
            shares_pr = pr_number is not None and s_pr is not None and s_pr == pr_number
            shares_sha = bool(candidate_sha) and bool(s_sha) and s_sha == candidate_sha
            if not (shares_pr or shares_sha):
                continue
            if pr_number is None and s_pr is not None:
                pr_number = s_pr
            if not candidate_sha and s_sha:
                candidate_sha = s_sha
        compatible_sources.append(src)

    # A positive child must never mask an explicit veto for the same artifact.
    def _verified_flag(key: str) -> bool | None:
        flags = [src[key] for src in compatible_sources if isinstance(src.get(key), bool)]
        return all(flags) if flags else None

    engineering_rolled_back = any(src.get("rolled_back") is True for src in compatible_sources)
    effective_rolled_back = bool(rollback_flag) or engineering_rolled_back

    if _verified_flag("outcome_verified") is False or any(
        src.get("retirement_only") is True for src in compatible_sources
    ):
        return {
            "outcome_verified": False,
            "retirement_only": True,
            "pr_number": pr_number,
            "candidate_sha": candidate_sha,
            "ci_passed": False,
            "first_pass_ci": False,
            "merged": False,
            "first_pass_merge": False,
            "rolled_back": effective_rolled_back,
            "verifier_verdict": "",
            "independent_verifier_passed": False,
            "verified_pass": False,
            "reward_scalar": 0.0,
            "verified_non_pr_outcome": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED",
            "decision_effect_enforced": False,
            "decision_effect_gate_failures": [],
            "done_sentinel_data": done_sentinel_data,
        }

    ci_passed = _verified_flag("ci_passed")
    explicit_first_pass_ci = _verified_flag("first_pass_ci")
    if ci_passed is None and explicit_first_pass_ci is not None:
        ci_passed = explicit_first_pass_ci

    merged = _verified_flag("merged")
    explicit_first_pass_merge = _verified_flag("first_pass_merge")
    if merged is None and explicit_first_pass_merge is not None:
        merged = explicit_first_pass_merge

    verdicts: set[str] = set()
    non_pr_receipt = False
    for src in compatible_sources:
        verdicts.add(str(src.get("verifier_verdict") or "").strip().upper())
        raw_non_pr = src.get("verified_non_pr_outcome")
        if raw_non_pr is True:
            non_pr_receipt = True
        elif isinstance(raw_non_pr, dict):
            for key in ("verdict", "verifier_verdict"):
                nv = str(raw_non_pr.get(key) or "").strip().upper()
                if nv in {"PASS", "FAIL"}:
                    non_pr_receipt = True
                    verdicts.add(nv)

    verifier_verdict = "FAIL" if "FAIL" in verdicts else "PASS" if "PASS" in verdicts else ""
    verified_non_pr_outcome = non_pr_receipt and bool(verifier_verdict)
    independent_verifier_passed = _verified_flag("independent_verifier_passed")
    if verifier_verdict == "FAIL":
        independent_verifier_passed = False
    elif verifier_verdict == "PASS" and independent_verifier_passed is None:
        independent_verifier_passed = True

    has_explicit_verification = (
        ci_passed is not None
        or merged is not None
        or independent_verifier_passed is not None
        or verifier_verdict in {"PASS", "FAIL"}
        or (engineering_rolled_back and (pr_number is not None or bool(candidate_sha)))
    )
    has_artifact_binding = (
        pr_number is not None
        or bool(candidate_sha)
        or verified_non_pr_outcome
    )
    outcome_verified = bool(has_explicit_verification and has_artifact_binding)

    if not outcome_verified:
        return {
            "outcome_verified": False,
            "retirement_only": True,
            "pr_number": pr_number,
            "candidate_sha": candidate_sha,
            "ci_passed": False,
            "first_pass_ci": False,
            "merged": False,
            "first_pass_merge": False,
            "rolled_back": effective_rolled_back,
            "verifier_verdict": verifier_verdict,
            "independent_verifier_passed": False,
            "verified_pass": False,
            "reward_scalar": 0.0,
            "verified_non_pr_outcome": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED",
            "decision_effect_enforced": False,
            "decision_effect_gate_failures": [],
            "ci_evaluated": False,
            "verifier_evaluated": False,
            "predicted_prob": _extract_predicted_defect_prob(compatible_sources),
            "done_sentinel_data": done_sentinel_data,
        }

    merged_out = bool(merged is True)
    first_pass_merge_out = (
        explicit_first_pass_merge if explicit_first_pass_merge is not None else merged_out
    )
    ci_out = bool(ci_passed is True)
    first_pass_ci_out = (
        explicit_first_pass_ci if explicit_first_pass_ci is not None else ci_out
    )
    iv_out = bool(independent_verifier_passed is True)
    # A retry may merge after first-pass CI failure. An explicit verifier
    # rejection still defeats both merge and non-PR credit.
    non_pr_success = verified_non_pr_outcome and iv_out and ci_passed is not False
    decision_info = _evaluate_retire_decision_effect(
        compatible_sources,
        merged_out=merged_out,
        rolled_back=effective_rolled_back,
    )
    verified_success = (
        not effective_rolled_back
        and independent_verifier_passed is not False
        and _verified_flag("verified_pass") is not False
        and (merged_out or non_pr_success)
        and (not decision_info["decision_effect_enforced"] or decision_info["operational_credit"] > 0.0)
    )
    return {
        "outcome_verified": True,
        "retirement_only": False,
        "pr_number": pr_number,
        "candidate_sha": candidate_sha,
        "ci_passed": ci_out,
        "first_pass_ci": first_pass_ci_out,
        "merged": merged_out,
        "first_pass_merge": first_pass_merge_out,
        "rolled_back": effective_rolled_back,
        "verifier_verdict": verifier_verdict,
        "independent_verifier_passed": iv_out,
        "verified_pass": verified_success,
        "reward_scalar": 1.0 if verified_success else 0.0,
        "verified_non_pr_outcome": verified_non_pr_outcome,
        "operational_credit": decision_info["operational_credit"],
        "decision_effect_state": decision_info["decision_effect_state"],
        "decision_effect_enforced": decision_info["decision_effect_enforced"],
        "decision_effect_gate_failures": decision_info["decision_effect_gate_failures"],
        "ci_evaluated": (ci_passed is not None or explicit_first_pass_ci is not None),
        "verifier_evaluated": (independent_verifier_passed is not None or bool(verifier_verdict)),
        "predicted_prob": _extract_predicted_defect_prob(compatible_sources),
        "done_sentinel_data": done_sentinel_data,
    }
