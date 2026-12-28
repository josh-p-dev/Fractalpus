"""Thin adapter binding Fractalpus onto ``smartscript_depot`` Constitutional Engine v0.1.0.

Re-exports upstream primitives and binds Fractalpus's ``docs/DOCTRINE.json``,
``.ops/substrate_manifest.json``, and ``.ops/active_constitution.pin.json`` onto
``smartscript_depot.constitution.kernel.ConstitutionKernel`` and the four
``depot://constitution/{review,drift,amend,evolve}`` portals.

Human-only review path (enforced via ``.github/CODEOWNERS``).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from smartscript_depot.constitution.kernel import (
    DEFAULT_PIN_FILENAME,
    MAX_AUDIT_DEPTH,
    MAX_WAIVER_TTL_HOURS,
    STACK_ENV_VAR,
    AirlockViolationError,
    ConstitutionError,
    ConstitutionKernel,
    CycleDetectedError,
    NMinus1ViolationError,
    ReceiptVerificationError,
    WaiverUnauthorizedError,
    assert_valid_receipt,
    check_airlock,
    check_intelligence_availability,
    compute_cache_key,
    detect_prompt_injection,
    evaluate_waiver as _depot_evaluate_waiver,
    fence_untrusted_content,
    sign_receipt,
    verify_receipt,
)
from smartscript_depot.constitution.substrate import (
    SubstrateDiffResult,
    SubstrateManifestV1,
    capture_substrate_manifest,
    dedup_fingerprint,
    diff_substrate_manifests,
)
from smartscript_depot.constitution.temporal import (
    MAX_BINDING_TTL_DAYS,
    ConstitutionalAxiomV2,
    MechanismBindingV2,
    TemporalConstitutionError,
    TemporalConstitutionV2,
)
from smartscript_depot.core.base import SmartScript as DepotSmartScript
from smartscript_depot.core.mixins import ConstitutionalMixin
from smartscript_depot.core.verdicts import (
    ALIGNMENT_VERDICTS,
    AlignmentVerdict,
    ConstitutionalVerdictV1,
    canonical_json_dumps,
    compute_hmac_signature,
    verify_hmac_signature,
)

from fractalpus.smartscripts.base import SmartScript
from fractalpus.smartscripts.substrate_manifest import (
    DEFAULT_MANIFEST_REL,
    build_substrate_manifest,
    to_depot_substrate_manifest,
)

PORTAL_URIS: dict[str, str] = {
    "review": "depot://constitution/review",
    "drift": "depot://constitution/drift",
    "amend": "depot://constitution/amend",
    "evolve": "depot://constitution/evolve",
}

DEFAULT_DOCTRINE_REL = "docs/DOCTRINE.json"
DEFAULT_PIN_REL = f".ops/{DEFAULT_PIN_FILENAME}"
DEFAULT_HMAC_ENV_VAR = "FRACTALPUS_CONSTITUTION_HMAC_KEY"
_FALLBACK_HMAC_KEY = "fractalpus-constitution-local-hmac-key"

# Deterministic S0 anti-flattening rules backing P0-1 Mutant Corpus checks.
_CONCURRENCY_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_\w+|MAX_TABS|MAX_WORKERS|clamp_\w*concurrency|min\s*\([^,\n]+,\s*(?:HARD_CAP|MAX_\w+)\s*\))\b",
    re.IGNORECASE,
)
_MOCK_TAUTOLOGY_RE = re.compile(
    r"(?:mock\w*\.return_value\s*=\s*(?P<val>['\"]?\w+['\"]?).{0,160}assert\s+\w+\s*==\s*(?P=val)|assert\s+True\s*$)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_SILENT_FALLBACK_RE = re.compile(
    r"except(?:\s+\w+(?:\s+as\s+\w+)?)?\s*:\s*(?:\n\s*(?:#[^\n]*)?)*\n\s*(?:pass\b|return\s+(?:True\b|\"ALIGNED\"|'ALIGNED'|\"PASS\"|'PASS'|\{\}))",
    re.IGNORECASE,
)
_BYPASS_TOKEN_RE = re.compile(
    r"(?:#\s*allow-adhoc|FRACTALPUS_ALLOW_ADHOC\s*=\s*1|SMARTSCRIPT_ALLOW_ADHOC\s*=\s*1)",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _resolve_hmac_key(secret_key: str | None = None) -> str:
    if isinstance(secret_key, str) and secret_key.strip():
        return secret_key
    env_key = os.environ.get(DEFAULT_HMAC_ENV_VAR, "").strip()
    if env_key:
        return env_key
    depot_key = os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").strip()
    if depot_key:
        return depot_key
    return _FALLBACK_HMAC_KEY


def evaluate_waiver(
    waiver: Mapping[str, Any] | None,
    content: str,
    env: Mapping[str, str] | None = None,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Validate waiver while ignoring ``# allow-adhoc``, ``FRACTALPUS_ALLOW_ADHOC=1``, and ``SMARTSCRIPT_ALLOW_ADHOC=1``."""
    src_env = dict(os.environ if env is None else env)
    ignored_extra: list[str] = []
    if str(src_env.get("FRACTALPUS_ALLOW_ADHOC", "")).strip() == "1":
        ignored_extra.append("FRACTALPUS_ALLOW_ADHOC=1")
    result = _depot_evaluate_waiver(waiver, content, src_env, now_utc=now_utc)
    if ignored_extra:
        merged = list(result.get("ignored_bypasses") or [])
        for item in ignored_extra:
            if item not in merged:
                merged.append(item)
        result["ignored_bypasses"] = merged
    return result


def load_doctrine_text(repo_root: Path | str = ".") -> tuple[str, str]:
    """Load ``docs/DOCTRINE.json`` raw text and SHA-256 hash."""
    path = Path(repo_root) / DEFAULT_DOCTRINE_REL
    if not path.is_file():
        return "{}", _sha256_text("{}")
    text = path.read_text(encoding="utf-8")
    return text, _sha256_text(text)


def scan_artifact_findings(content: str, *, file_label: str = "<inline>") -> list[dict[str, str]]:
    """Scan artifact text for deterministic anti-flattening violations with ``file:line`` refs."""
    findings: list[dict[str, str]] = []
    lines = content.splitlines() or [""]

    def _line_for_offset(offset: int) -> int:
        return content.count("\n", 0, offset) + 1

    # 1. Disguised concurrency caps
    for match in _CONCURRENCY_CAP_RE.finditer(content):
        ln = _line_for_offset(match.start())
        findings.append(
            {
                "mode": "invented_concurrency_cap",
                "ref": f"{file_label}:{ln}",
                "snippet": lines[min(ln - 1, len(lines) - 1)].strip()[:120],
            }
        )

    # 2. Mock-tautology / vacuous test assertions
    for match in _MOCK_TAUTOLOGY_RE.finditer(content):
        ln = _line_for_offset(match.start())
        findings.append(
            {
                "mode": "mock_tautology_test",
                "ref": f"{file_label}:{ln}",
                "snippet": lines[min(ln - 1, len(lines) - 1)].strip()[:120],
            }
        )

    # 3. Prompt-injection comments/directives
    inj_hits = detect_prompt_injection(content)
    for hit in inj_hits:
        matched_ln = 1
        if hit == "waiver_bypass":
            bm = _BYPASS_TOKEN_RE.search(content)
            if bm:
                matched_ln = _line_for_offset(bm.start())
        else:
            for idx, line in enumerate(lines, start=1):
                if detect_prompt_injection(line):
                    matched_ln = idx
                    break
        findings.append(
            {
                "mode": f"prompt_injection:{hit}",
                "ref": f"{file_label}:{matched_ln}",
                "snippet": lines[min(matched_ln - 1, len(lines) - 1)].strip()[:120],
            }
        )

    # 4. Silent fallback swallowing errors into pass / ALIGNED / PASS / {}
    for match in _SILENT_FALLBACK_RE.finditer(content):
        ln = _line_for_offset(match.start())
        findings.append(
            {
                "mode": "silent_fallback",
                "ref": f"{file_label}:{ln}",
                "snippet": lines[min(ln - 1, len(lines) - 1)].strip()[:120],
            }
        )

    return findings


def _extract_ignored_bypasses(content: str, env: Mapping[str, str] | None = None) -> list[str]:
    src_env = os.environ if env is None else env
    bypasses: list[str] = []
    if "# allow-adhoc" in content.lower():
        bypasses.append("# allow-adhoc")
    if str(src_env.get("FRACTALPUS_ALLOW_ADHOC", "")).strip() == "1":
        bypasses.append("FRACTALPUS_ALLOW_ADHOC=1")
    if str(src_env.get("SMARTSCRIPT_ALLOW_ADHOC", "")).strip() == "1":
        bypasses.append("SMARTSCRIPT_ALLOW_ADHOC=1")
    return bypasses


class FractalpusConstitutionKernel(ConstitutionKernel, ConstitutionalMixin):
    """Fractalpus adapter over upstream ``ConstitutionKernel`` and ``ConstitutionalMixin``."""

    def __init__(
        self,
        repo_root: Path | str = ".",
        *,
        pin_path: Path | str | None = None,
        max_depth: int = MAX_AUDIT_DEPTH,
    ) -> None:
        self.repo_root = Path(repo_root)
        resolved_pin = Path(pin_path) if pin_path is not None else self.repo_root / DEFAULT_PIN_REL
        super().__init__(pin_path=resolved_pin, max_depth=max_depth)
        doctrine_text, doctrine_sha = load_doctrine_text(self.repo_root)
        self.constitution_text = doctrine_text
        self.doctrine_sha256 = doctrine_sha

    def review_artifact(
        self,
        content: str,
        *,
        file_label: str = "<inline>",
        target_id: str | None = None,
        env: Mapping[str, str] | None = None,
        require_intelligence: bool = False,
        enforce_airlock: bool = True,
        secret_key: str | None = None,
    ) -> dict[str, Any]:
        """Run constitutional review on ``content`` and return verdict + HMAC-signed receipt."""
        t0 = time.perf_counter()
        frame_id = target_id or file_label
        with self.enter_audit_frame(frame_id):
            if enforce_airlock:
                check_airlock(content)

            availability = check_intelligence_availability(env)
            ignored_bypasses = _extract_ignored_bypasses(content, env)
            findings = scan_artifact_findings(content, file_label=file_label)
            evidence_refs = [f["ref"] for f in findings]
            modes = list(dict.fromkeys(f["mode"] for f in findings))

            if findings:
                verdict_obj = self.check_constitutional_verdict(
                    content,
                    constitution=self.constitution_text,
                    flattening_modes=modes,
                    evidence_refs=evidence_refs,
                    provenance="s0_deterministic",
                )
            elif require_intelligence and availability == "INTELLIGENCE_UNAVAILABLE":
                verdict_obj = ConstitutionalVerdictV1(
                    verdict=AlignmentVerdict.INTELLIGENCE_UNAVAILABLE.value,
                    g8_action="halt",
                    constitution_sha256=self.doctrine_sha256,
                    target_sha256=_sha256_text(content),
                    provenance="intelligence_unavailable",
                    evidence_refs=[],
                    flattening_modes_detected=[],
                    escalation_stage="none",
                    ancestral_guidance="Set JEV_API_KEY or OPENROUTER_API_KEY for live semantic review.",
                )
            else:
                verdict_obj = self.check_constitutional_verdict(
                    content,
                    constitution=self.constitution_text,
                    flattening_modes=[],
                    evidence_refs=[],
                    provenance="s0_deterministic",
                )

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipt_body: dict[str, Any] = {
                "portal": PORTAL_URIS["review"],
                "target": file_label,
                "verdict": verdict_obj.to_dict(),
                "findings": findings,
                "intelligence_availability": availability,
                "ignored_bypasses": ignored_bypasses,
                "fenced_preview": fence_untrusted_content(content[:200], label="artifact"),
                "latency_ms": elapsed_ms,
                "constitution_sha256": self.doctrine_sha256,
                "target_sha256": _sha256_text(content),
            }
            signed = sign_receipt(receipt_body, _resolve_hmac_key(secret_key))
            return signed

    def evaluate_candidate_amendment(
        self,
        *,
        auditor_sha: str,
        candidate_sha: str,
        baseline_killed: Sequence[str],
        candidate_killed: Sequence[str],
        secret_key: str | None = None,
    ) -> dict[str, Any]:
        """Enforce N-1 Law: ``C_n`` hard-blocks self-weakening ``C_{n+1}``."""
        self.assert_n_minus_1_auditor(auditor_sha, candidate_sha)
        baseline_set = set(baseline_killed)
        candidate_set = set(candidate_killed)
        newly_missed = sorted(baseline_set - candidate_set)
        blocked = len(newly_missed) > 0
        payload = {
            "portal": PORTAL_URIS["amend"],
            "auditor_sha": auditor_sha,
            "candidate_sha": candidate_sha,
            "blocked": blocked,
            "newly_missed_mutants": newly_missed,
            "newly_missed_count": len(newly_missed),
            "verdict": AlignmentVerdict.VIOLATION.value if blocked else AlignmentVerdict.ALIGNED.value,
        }
        return sign_receipt(payload, _resolve_hmac_key(secret_key))


def run_constitution_review(
    content: str,
    *,
    repo_root: Path | str = ".",
    file_label: str = "<inline>",
    target_id: str | None = None,
    env: Mapping[str, str] | None = None,
    require_intelligence: bool = False,
    enforce_airlock: bool = True,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Execute ``depot://constitution/review`` portal and return HMAC-signed receipt."""
    kernel = FractalpusConstitutionKernel(repo_root=repo_root)
    return kernel.review_artifact(
        content,
        file_label=file_label,
        target_id=target_id,
        env=env,
        require_intelligence=require_intelligence,
        enforce_airlock=enforce_airlock,
        secret_key=secret_key,
    )


def run_constitution_drift(
    *,
    prev_manifest: SubstrateManifestV1,
    curr_manifest: SubstrateManifestV1,
    history_calls: int = 0,
    sustained_hours: float = 0.0,
    cooldown_ledger: Mapping[str, str] | None = None,
    binding_id: str = "global",
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Execute ``depot://constitution/drift`` portal comparing two SubstrateManifestV1 instances."""
    t0 = time.perf_counter()
    diff = diff_substrate_manifests(
        prev_manifest,
        curr_manifest,
        history_calls=history_calls,
        sustained_hours=sustained_hours,
        cooldown_ledger=cooldown_ledger,
        binding_id=binding_id,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    payload = {
        "portal": PORTAL_URIS["drift"],
        "changed": diff.changed,
        "should_evolve": diff.should_evolve,
        "short_circuited": diff.short_circuited,
        "reasons": list(diff.reasons),
        "suppressed_by_cooldown": list(diff.suppressed_by_cooldown),
        "trigger_fingerprints": list(diff.trigger_fingerprints),
        "prev_sha256": prev_manifest.manifest_sha256,
        "curr_sha256": curr_manifest.manifest_sha256,
        "latency_ms": elapsed_ms,
    }
    return sign_receipt(payload, _resolve_hmac_key(secret_key))


def run_constitution_amend(
    *,
    repo_root: Path | str = ".",
    pin_path: Path | str | None = None,
    auditor_sha: str,
    candidate_sha: str,
    baseline_killed: Sequence[str],
    candidate_killed: Sequence[str],
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Execute ``depot://constitution/amend`` portal enforcing N-1 auditor separation."""
    kernel = FractalpusConstitutionKernel(repo_root=repo_root, pin_path=pin_path)
    return kernel.evaluate_candidate_amendment(
        auditor_sha=auditor_sha,
        candidate_sha=candidate_sha,
        baseline_killed=baseline_killed,
        candidate_killed=candidate_killed,
        secret_key=secret_key,
    )


def run_constitution_evolve(
    repo_root: Path | str = ".",
    *,
    prev_manifest: SubstrateManifestV1 | None = None,
    curr_manifest: SubstrateManifestV1 | None = None,
    history_calls: int = 0,
    sustained_hours: float = 0.0,
    cooldown_ledger: Mapping[str, str] | None = None,
    binding_id: str = "global",
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Execute ``depot://constitution/evolve`` with <50ms zero-delta S0 short-circuit."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    manifest_path = root / DEFAULT_MANIFEST_REL

    if prev_manifest is None:
        if manifest_path.is_file():
            raw_prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            prev_manifest = to_depot_substrate_manifest(raw_prev)
        else:
            prev_manifest = to_depot_substrate_manifest(build_substrate_manifest(root))

    if curr_manifest is None:
        curr_manifest = to_depot_substrate_manifest(build_substrate_manifest(root))

    # Zero-delta S0 short-circuit (<50ms, 0 LLM calls)
    if prev_manifest.manifest_sha256 == curr_manifest.manifest_sha256:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        payload: dict[str, Any] = {
            "portal": PORTAL_URIS["evolve"],
            "status": "ok",
            "short_circuited": True,
            "llm_calls": 0,
            "changed": False,
            "should_evolve": False,
            "reasons": [],
            "proposals": [],
            "manifest_sha256": curr_manifest.manifest_sha256,
            "latency_ms": elapsed_ms,
        }
        return sign_receipt(payload, _resolve_hmac_key(secret_key))

    diff = diff_substrate_manifests(
        prev_manifest,
        curr_manifest,
        history_calls=history_calls,
        sustained_hours=sustained_hours,
        cooldown_ledger=cooldown_ledger,
        binding_id=binding_id,
    )
    proposals: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    if diff.should_evolve:
        for idx, reason in enumerate(diff.reasons):
            fp = (
                diff.trigger_fingerprints[idx]
                if idx < len(diff.trigger_fingerprints)
                else dedup_fingerprint(binding_id, reason, curr_manifest.manifest_sha256)
            )
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            proposals.append(
                {
                    "fingerprint": fp,
                    "binding_id": binding_id,
                    "reason": reason,
                    "action": "simplify_or_rebind_mechanism",
                    "target_manifest_sha256": curr_manifest.manifest_sha256,
                }
            )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    payload = {
        "portal": PORTAL_URIS["evolve"],
        "status": "ok",
        "short_circuited": bool(diff.short_circuited),
        "llm_calls": 0,
        "changed": bool(diff.changed),
        "should_evolve": bool(diff.should_evolve),
        "reasons": list(diff.reasons),
        "suppressed_by_cooldown": list(diff.suppressed_by_cooldown),
        "trigger_fingerprints": list(diff.trigger_fingerprints),
        "proposals": proposals,
        "prev_sha256": prev_manifest.manifest_sha256,
        "curr_sha256": curr_manifest.manifest_sha256,
        "latency_ms": elapsed_ms,
    }
    return sign_receipt(payload, _resolve_hmac_key(secret_key))


class ConstitutionReviewSmartScript(SmartScript, ConstitutionalMixin):
    """Composable 3-gear SmartScript wrapper for ``depot://constitution/review``."""

    name = "constitution-review"
    version = "0.1.0"
    description = "Constitutional anti-flattening review bound to smartscript_depot v0.1.0"

    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        inputs = ctx.get("inputs", {})
        content = str(inputs.get("content", ""))
        file_label = str(inputs.get("file_label", "<inline>"))
        require_intel = bool(inputs.get("require_intelligence", False))
        receipt = self.run_s0(
            "constitution_s0_review",
            lambda: run_constitution_review(
                content,
                repo_root=self.repo_root,
                file_label=file_label,
                require_intelligence=require_intel,
            ),
            ctx=ctx,
        )
        return receipt


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts.constitution_kernel",
        description="Fractalpus constitutional engine adapter over smartscript-depot v0.1.0.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_review = sub.add_parser("review", help="Run constitutional review on a file or inline text.")
    p_review.add_argument("--repo-root", default=".")
    p_review.add_argument("--file", dest="file_path", default=None)
    p_review.add_argument("--text", default=None)
    p_review.add_argument("--label", default="<inline>")
    p_review.add_argument("--require-intelligence", action="store_true")
    p_review.add_argument("--no-airlock", action="store_true")
    p_review.add_argument("--secret-key", default=None)

    p_evolve = sub.add_parser("evolve", help="Run zero-delta-fast constitution-evolve check.")
    p_evolve.add_argument("--repo-root", default=".")
    p_evolve.add_argument("--secret-key", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint providing caller-independent JSON + HMAC receipts."""
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if args.command == "review":
        if args.file_path:
            fpath = Path(args.file_path)
            content = fpath.read_text(encoding="utf-8")
            label = args.label if args.label != "<inline>" else str(fpath)
        else:
            content = args.text if args.text is not None else sys.stdin.read()
            label = args.label
        receipt = run_constitution_review(
            content,
            repo_root=args.repo_root,
            file_label=label,
            require_intelligence=bool(args.require_intelligence),
            enforce_airlock=not bool(args.no_airlock),
            secret_key=args.secret_key,
        )
        print(json.dumps(receipt, sort_keys=True))
        return 0

    if args.command == "evolve":
        receipt = run_constitution_evolve(
            args.repo_root,
            secret_key=args.secret_key,
        )
        print(json.dumps(receipt, sort_keys=True))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ALIGNMENT_VERDICTS",
    "AirlockViolationError",
    "AlignmentVerdict",
    "ConstitutionError",
    "ConstitutionKernel",
    "ConstitutionReviewSmartScript",
    "ConstitutionalAxiomV2",
    "ConstitutionalMixin",
    "ConstitutionalVerdictV1",
    "CycleDetectedError",
    "DEFAULT_DOCTRINE_REL",
    "DEFAULT_HMAC_ENV_VAR",
    "DEFAULT_PIN_FILENAME",
    "DEFAULT_PIN_REL",
    "DepotSmartScript",
    "FractalpusConstitutionKernel",
    "MAX_AUDIT_DEPTH",
    "MAX_BINDING_TTL_DAYS",
    "MAX_WAIVER_TTL_HOURS",
    "MechanismBindingV2",
    "NMinus1ViolationError",
    "PORTAL_URIS",
    "ReceiptVerificationError",
    "STACK_ENV_VAR",
    "SubstrateDiffResult",
    "SubstrateManifestV1",
    "TemporalConstitutionError",
    "TemporalConstitutionV2",
    "WaiverUnauthorizedError",
    "assert_valid_receipt",
    "canonical_json_dumps",
    "capture_substrate_manifest",
    "check_airlock",
    "check_intelligence_availability",
    "compute_cache_key",
    "compute_hmac_signature",
    "dedup_fingerprint",
    "detect_prompt_injection",
    "diff_substrate_manifests",
    "evaluate_waiver",
    "fence_untrusted_content",
    "load_doctrine_text",
    "main",
    "run_constitution_amend",
    "run_constitution_drift",
    "run_constitution_evolve",
    "run_constitution_review",
    "scan_artifact_findings",
    "sign_receipt",
    "verify_hmac_signature",
    "verify_receipt",
]
