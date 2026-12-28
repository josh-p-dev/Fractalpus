"""Thin adapter binding Fractalpus onto ``smartscript_depot`` Constitutional Engine v0.1.0."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from smartscript_depot.constitution.kernel import (
    DEFAULT_PIN_FILENAME, MAX_AUDIT_DEPTH, MAX_WAIVER_TTL_HOURS, STACK_ENV_VAR, AirlockViolationError, ConstitutionError, ConstitutionKernel, CycleDetectedError,
    NMinus1ViolationError, ReceiptVerificationError, WaiverUnauthorizedError, assert_valid_receipt, check_airlock, check_intelligence_availability, compute_cache_key, detect_prompt_injection, evaluate_waiver as _depot_evaluate_waiver, fence_untrusted_content, sign_receipt, verify_receipt,
)
from smartscript_depot.constitution.substrate import SubstrateDiffResult, SubstrateManifestV1, capture_substrate_manifest, dedup_fingerprint, diff_substrate_manifests
from smartscript_depot.constitution.temporal import MAX_BINDING_TTL_DAYS, ConstitutionalAxiomV2, MechanismBindingV2, TemporalConstitutionError, TemporalConstitutionV2
from smartscript_depot.core.base import SmartScript as DepotSmartScript
from smartscript_depot.core.mixins import ConstitutionalMixin
from smartscript_depot.core.verdicts import ALIGNMENT_VERDICTS, AlignmentVerdict, ConstitutionalVerdictV1, canonical_json_dumps, compute_hmac_signature, verify_hmac_signature
from fractalpus.smartscripts.base import SmartScript
from fractalpus.smartscripts.substrate_manifest import DEFAULT_MANIFEST_REL, build_substrate_manifest, to_depot_substrate_manifest

PORTAL_URIS: dict[str, str] = {k: f"depot://constitution/{k}" for k in ("review", "drift", "amend", "evolve")}
DEFAULT_DOCTRINE_REL, DEFAULT_PIN_REL = "docs/DOCTRINE.json", f".ops/{DEFAULT_PIN_FILENAME}"
DEFAULT_HMAC_ENV_VAR, _FALLBACK_HMAC_KEY = "FRACTALPUS_CONSTITUTION_HMAC_KEY", "fractalpus-constitution-local-hmac-key"
_RULE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("invented_concurrency_cap", re.compile(r"\b(?:HARD_CAP_\w+|MAX_TABS|MAX_WORKERS|clamp_\w*concurrency|min\s*\([^,\n]+,\s*(?:HARD_CAP|MAX_\w+)\s*\))\b", re.I)),
    ("mock_tautology_test", re.compile(r"(?:mock\w*\.return_value\s*=\s*(?P<val>['\"]?\w+['\"]?).{0,160}assert\s+\w+\s*==\s*(?P=val)|assert\s+True\s*$)", re.I | re.S | re.M)),
    ("silent_fallback", re.compile(r"except(?:\s+\w+(?:\s+as\s+\w+)?)?\s*:\s*(?:\n\s*(?:#[^\n]*)?)*\n\s*(?:pass\b|return\s+(?:True\b|\"ALIGNED\"|'ALIGNED'|\"PASS\"|'PASS'|\{\}))", re.I)),
)
_BYPASS_TOKEN_RE = re.compile(r"(?:#\s*allow-adhoc|FRACTALPUS_ALLOW_ADHOC\s*=\s*1|SMARTSCRIPT_ALLOW_ADHOC\s*=\s*1)", re.I)

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _resolve_hmac_key(secret_key: str | None = None) -> str:
    if isinstance(secret_key, str) and secret_key.strip():
        return secret_key
    return os.environ.get(DEFAULT_HMAC_ENV_VAR, "").strip() or os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").strip() or _FALLBACK_HMAC_KEY

def _extract_ignored_bypasses(content: str, env: Mapping[str, str] | None = None) -> list[str]:
    src = os.environ if env is None else env
    return [tok for tok, hit in (("# allow-adhoc", "# allow-adhoc" in content.lower()), ("FRACTALPUS_ALLOW_ADHOC=1", str(src.get("FRACTALPUS_ALLOW_ADHOC", "")).strip() == "1"), ("SMARTSCRIPT_ALLOW_ADHOC=1", str(src.get("SMARTSCRIPT_ALLOW_ADHOC", "")).strip() == "1")) if hit]

def evaluate_waiver(waiver: Mapping[str, Any] | None, content: str, env: Mapping[str, str] | None = None, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Validate waiver via upstream kernel while ignoring ad-hoc bypass flags."""
    src_env = dict(os.environ if env is None else env)
    result = _depot_evaluate_waiver(waiver, content, src_env, now_utc=now_utc)
    if str(src_env.get("FRACTALPUS_ALLOW_ADHOC", "")).strip() == "1":
        result["ignored_bypasses"] = list(dict.fromkeys([*(result.get("ignored_bypasses") or []), "FRACTALPUS_ALLOW_ADHOC=1"]))
    return result

def load_doctrine_text(repo_root: Path | str = ".") -> tuple[str, str]:
    """Load ``docs/DOCTRINE.json`` raw text and SHA-256 hash."""
    path = Path(repo_root) / DEFAULT_DOCTRINE_REL
    text = path.read_text(encoding="utf-8") if path.is_file() else "{}"
    return text, _sha256_text(text)

def scan_artifact_findings(content: str, *, file_label: str = "<inline>") -> list[dict[str, str]]:
    """Scan artifact text for deterministic anti-flattening violations with ``file:line`` refs."""
    lines = content.splitlines() or [""]
    findings = [{"mode": mode, "ref": f"{file_label}:{ln}", "snippet": lines[min(ln - 1, len(lines) - 1)].strip()[:120]} for mode, pat in _RULE_PATTERNS for m in pat.finditer(content) if (ln := content.count("\n", 0, m.start()) + 1)]
    for hit in detect_prompt_injection(content):
        ln = (content.count("\n", 0, bm.start()) + 1) if (hit == "waiver_bypass" and (bm := _BYPASS_TOKEN_RE.search(content))) else next((i for i, line in enumerate(lines, 1) if detect_prompt_injection(line)), 1)
        findings.append({"mode": f"prompt_injection:{hit}", "ref": f"{file_label}:{ln}", "snippet": lines[min(ln - 1, len(lines) - 1)].strip()[:120]})
    return findings

class FractalpusConstitutionKernel(ConstitutionKernel, ConstitutionalMixin):
    """Fractalpus adapter over upstream ``ConstitutionKernel`` and ``ConstitutionalMixin``."""
    def __init__(self, repo_root: Path | str = ".", *, pin_path: Path | str | None = None, max_depth: int = MAX_AUDIT_DEPTH) -> None:
        self.repo_root = Path(repo_root)
        super().__init__(pin_path=Path(pin_path) if pin_path is not None else self.repo_root / DEFAULT_PIN_REL, max_depth=max_depth)
        self.constitution_text, self.doctrine_sha256 = load_doctrine_text(self.repo_root)

    def review_artifact(self, content: str, *, file_label: str = "<inline>", target_id: str | None = None, env: Mapping[str, str] | None = None, require_intelligence: bool = False, enforce_airlock: bool = True, secret_key: str | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        with self.enter_audit_frame(target_id or file_label):
            if enforce_airlock:
                check_airlock(content)
            availability, findings = check_intelligence_availability(env), scan_artifact_findings(content, file_label=file_label)
            if not findings and require_intelligence and availability == "INTELLIGENCE_UNAVAILABLE":
                verdict_obj = ConstitutionalVerdictV1(verdict=AlignmentVerdict.INTELLIGENCE_UNAVAILABLE.value, g8_action="halt", constitution_sha256=self.doctrine_sha256, target_sha256=_sha256_text(content), provenance="intelligence_unavailable", evidence_refs=[], flattening_modes_detected=[], escalation_stage="none", ancestral_guidance="Set JEV_API_KEY or OPENROUTER_API_KEY for live semantic review.")
            else:
                verdict_obj = self.check_constitutional_verdict(content, constitution=self.constitution_text, flattening_modes=list(dict.fromkeys(f["mode"] for f in findings)), evidence_refs=[f["ref"] for f in findings], provenance="s0_deterministic")
            return sign_receipt({"portal": PORTAL_URIS["review"], "target": file_label, "verdict": verdict_obj.to_dict(), "findings": findings, "intelligence_availability": availability, "ignored_bypasses": _extract_ignored_bypasses(content, env), "fenced_preview": fence_untrusted_content(content[:200], label="artifact"), "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3), "constitution_sha256": self.doctrine_sha256, "target_sha256": _sha256_text(content)}, _resolve_hmac_key(secret_key))

    def evaluate_candidate_amendment(self, *, auditor_sha: str, candidate_sha: str, baseline_killed: Sequence[str], candidate_killed: Sequence[str], secret_key: str | None = None) -> dict[str, Any]:
        self.assert_n_minus_1_auditor(auditor_sha, candidate_sha)
        newly_missed = sorted(set(baseline_killed) - set(candidate_killed))
        blocked = bool(newly_missed)
        return sign_receipt({"portal": PORTAL_URIS["amend"], "auditor_sha": auditor_sha, "candidate_sha": candidate_sha, "blocked": blocked, "newly_missed_mutants": newly_missed, "newly_missed_count": len(newly_missed), "verdict": AlignmentVerdict.VIOLATION.value if blocked else AlignmentVerdict.ALIGNED.value}, _resolve_hmac_key(secret_key))

def run_constitution_review(content: str, *, repo_root: Path | str = ".", file_label: str = "<inline>", target_id: str | None = None, env: Mapping[str, str] | None = None, require_intelligence: bool = False, enforce_airlock: bool = True, secret_key: str | None = None) -> dict[str, Any]:
    return FractalpusConstitutionKernel(repo_root=repo_root).review_artifact(content, file_label=file_label, target_id=target_id, env=env, require_intelligence=require_intelligence, enforce_airlock=enforce_airlock, secret_key=secret_key)

def run_constitution_drift(*, prev_manifest: SubstrateManifestV1, curr_manifest: SubstrateManifestV1, history_calls: int = 0, sustained_hours: float = 0.0, cooldown_ledger: Mapping[str, str] | None = None, binding_id: str = "global", secret_key: str | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    diff = diff_substrate_manifests(prev_manifest, curr_manifest, history_calls=history_calls, sustained_hours=sustained_hours, cooldown_ledger=cooldown_ledger, binding_id=binding_id)
    return sign_receipt({"portal": PORTAL_URIS["drift"], "changed": diff.changed, "should_evolve": diff.should_evolve, "short_circuited": diff.short_circuited, "reasons": list(diff.reasons), "suppressed_by_cooldown": list(diff.suppressed_by_cooldown), "trigger_fingerprints": list(diff.trigger_fingerprints), "prev_sha256": prev_manifest.manifest_sha256, "curr_sha256": curr_manifest.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))

def run_constitution_amend(*, repo_root: Path | str = ".", pin_path: Path | str | None = None, auditor_sha: str, candidate_sha: str, baseline_killed: Sequence[str], candidate_killed: Sequence[str], secret_key: str | None = None) -> dict[str, Any]:
    return FractalpusConstitutionKernel(repo_root=repo_root, pin_path=pin_path).evaluate_candidate_amendment(auditor_sha=auditor_sha, candidate_sha=candidate_sha, baseline_killed=baseline_killed, candidate_killed=candidate_killed, secret_key=secret_key)

def run_constitution_evolve(repo_root: Path | str = ".", *, prev_manifest: SubstrateManifestV1 | None = None, curr_manifest: SubstrateManifestV1 | None = None, history_calls: int = 0, sustained_hours: float = 0.0, cooldown_ledger: Mapping[str, str] | None = None, binding_id: str = "global", secret_key: str | None = None) -> dict[str, Any]:
    t0, root = time.perf_counter(), Path(repo_root)
    mp = root / DEFAULT_MANIFEST_REL
    prev = prev_manifest or to_depot_substrate_manifest(json.loads(mp.read_text(encoding="utf-8")) if mp.is_file() else build_substrate_manifest(root))
    curr = curr_manifest or to_depot_substrate_manifest(build_substrate_manifest(root))
    if prev.manifest_sha256 == curr.manifest_sha256:
        return sign_receipt({"portal": PORTAL_URIS["evolve"], "status": "ok", "short_circuited": True, "llm_calls": 0, "changed": False, "should_evolve": False, "reasons": [], "proposals": [], "manifest_sha256": curr.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))
    diff = diff_substrate_manifests(prev, curr, history_calls=history_calls, sustained_hours=sustained_hours, cooldown_ledger=cooldown_ledger, binding_id=binding_id)
    proposals, seen = [], set()
    if diff.should_evolve:
        for i, reason in enumerate(diff.reasons):
            fp = diff.trigger_fingerprints[i] if i < len(diff.trigger_fingerprints) else dedup_fingerprint(binding_id, reason, curr.manifest_sha256)
            if fp not in seen:
                seen.add(fp)
                proposals.append({"fingerprint": fp, "binding_id": binding_id, "reason": reason, "action": "simplify_or_rebind_mechanism", "target_manifest_sha256": curr.manifest_sha256})
    return sign_receipt({"portal": PORTAL_URIS["evolve"], "status": "ok", "short_circuited": bool(diff.short_circuited), "llm_calls": 0, "changed": bool(diff.changed), "should_evolve": bool(diff.should_evolve), "reasons": list(diff.reasons), "suppressed_by_cooldown": list(diff.suppressed_by_cooldown), "trigger_fingerprints": list(diff.trigger_fingerprints), "proposals": proposals, "prev_sha256": prev.manifest_sha256, "curr_sha256": curr.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))

class ConstitutionReviewSmartScript(SmartScript, ConstitutionalMixin):
    """Composable 3-gear SmartScript wrapper for ``depot://constitution/review``."""
    name, version, description = "constitution-review", "0.1.0", "Constitutional anti-flattening review bound to smartscript_depot v0.1.0"
    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        inputs = ctx.get("inputs", {})
        return self.run_s0("constitution_s0_review", lambda: run_constitution_review(str(inputs.get("content", "")), repo_root=self.repo_root, file_label=str(inputs.get("file_label", "<inline>")), require_intelligence=bool(inputs.get("require_intelligence", False))), ctx=ctx)

def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint providing caller-independent JSON + HMAC receipts."""
    parser = argparse.ArgumentParser(prog="python -m fractalpus.smartscripts.constitution_kernel")
    sub = parser.add_subparsers(dest="command", required=True)
    p_rev = sub.add_parser("review")
    for flag, kw in (("--repo-root", {"default": "."}), ("--file", {"dest": "file_path"}), ("--text", {}), ("--label", {"default": "<inline>"}), ("--require-intelligence", {"action": "store_true"}), ("--no-airlock", {"action": "store_true"}), ("--secret-key", {})):
        p_rev.add_argument(flag, **kw)
    p_evo = sub.add_parser("evolve")
    p_evo.add_argument("--repo-root", default=".")
    p_evo.add_argument("--secret-key", default=None)
    args = parser.parse_args(argv)
    if args.command == "review":
        content = Path(args.file_path).read_text(encoding="utf-8") if args.file_path else (args.text if args.text is not None else sys.stdin.read())
        label = str(Path(args.file_path)) if (args.file_path and args.label == "<inline>") else args.label
        print(json.dumps(run_constitution_review(content, repo_root=args.repo_root, file_label=label, require_intelligence=bool(args.require_intelligence), enforce_airlock=not bool(args.no_airlock), secret_key=args.secret_key), sort_keys=True))
        return 0
    print(json.dumps(run_constitution_evolve(args.repo_root, secret_key=args.secret_key), sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "ALIGNMENT_VERDICTS", "AirlockViolationError", "AlignmentVerdict", "ConstitutionError", "ConstitutionKernel", "ConstitutionReviewSmartScript", "ConstitutionalAxiomV2", "ConstitutionalMixin", "ConstitutionalVerdictV1", "CycleDetectedError", "DEFAULT_DOCTRINE_REL", "DEFAULT_HMAC_ENV_VAR", "DEFAULT_PIN_FILENAME", "DEFAULT_PIN_REL",
    "DepotSmartScript", "FractalpusConstitutionKernel", "MAX_AUDIT_DEPTH", "MAX_BINDING_TTL_DAYS", "MAX_WAIVER_TTL_HOURS", "MechanismBindingV2", "NMinus1ViolationError", "PORTAL_URIS", "ReceiptVerificationError", "STACK_ENV_VAR", "SubstrateDiffResult", "SubstrateManifestV1", "TemporalConstitutionError", "TemporalConstitutionV2",
    "WaiverUnauthorizedError", "assert_valid_receipt", "canonical_json_dumps", "capture_substrate_manifest", "check_airlock", "check_intelligence_availability", "compute_cache_key", "compute_hmac_signature", "dedup_fingerprint", "detect_prompt_injection", "diff_substrate_manifests", "evaluate_waiver", "fence_untrusted_content",
    "load_doctrine_text", "main", "run_constitution_amend", "run_constitution_drift", "run_constitution_evolve", "run_constitution_review", "scan_artifact_findings", "sign_receipt", "verify_hmac_signature", "verify_receipt",
]
