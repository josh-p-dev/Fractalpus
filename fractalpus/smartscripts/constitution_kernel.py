"""Thin adapter binding Fractalpus onto ``smartscript_depot`` Constitutional Engine v0.2.2."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.base import SmartScript

try:
    from fractalpus.smartscripts.substrate_manifest import (
        DEFAULT_MANIFEST_REL,
        build_substrate_manifest,
        to_depot_substrate_manifest,
    )
except ImportError:
    DEFAULT_MANIFEST_REL = ".ops/substrate_manifest.json"
    def _missing_substrate(*_a: Any, **_kw: Any) -> Any:
        raise ImportError("smartscript-depot is required")
    build_substrate_manifest = to_depot_substrate_manifest = _missing_substrate

try:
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
        fence_untrusted_content,
        sign_receipt,
        verify_receipt,
    )
    from smartscript_depot.constitution.kernel import (
        evaluate_candidate_amendment as _depot_evaluate_candidate_amendment,
    )
    from smartscript_depot.constitution.kernel import (
        evaluate_waiver as _depot_evaluate_waiver,
    )
    from smartscript_depot.constitution.kernel import (
        scan_artifact_findings as _depot_scan_artifact_findings,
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
    DEPOT_AVAILABLE = True
except ImportError:
    DEPOT_AVAILABLE = False
    DEFAULT_PIN_FILENAME, MAX_AUDIT_DEPTH, MAX_WAIVER_TTL_HOURS, MAX_BINDING_TTL_DAYS, STACK_ENV_VAR = "active_constitution.pin.json", 2, 24.0, 90, "SMARTSCRIPT_CONSTITUTION_STACK"
    ALIGNMENT_VERDICTS = ("ALIGNED", "VIOLATION", "ESCALATE_TO_CURIOUS_S2", "ESCALATE_TO_S2B", "INTELLIGENCE_UNAVAILABLE")
    ConstitutionError = type("ConstitutionError", (Exception,), {})
    AirlockViolationError, CycleDetectedError, NMinus1ViolationError, ReceiptVerificationError, WaiverUnauthorizedError, TemporalConstitutionError = (type(n, (ConstitutionError,), {}) for n in ("AirlockViolationError", "CycleDetectedError", "NMinus1ViolationError", "ReceiptVerificationError", "WaiverUnauthorizedError", "TemporalConstitutionError"))
    ConstitutionKernel, ConstitutionalMixin, DepotSmartScript, SubstrateDiffResult, SubstrateManifestV1, ConstitutionalAxiomV2, MechanismBindingV2, TemporalConstitutionV2, AlignmentVerdict, ConstitutionalVerdictV1 = (type(n, (), {}) for n in ("ConstitutionKernel", "ConstitutionalMixin", "DepotSmartScript", "SubstrateDiffResult", "SubstrateManifestV1", "ConstitutionalAxiomV2", "MechanismBindingV2", "TemporalConstitutionV2", "AlignmentVerdict", "ConstitutionalVerdictV1"))
    def _unavail(*_a: Any, **_kw: Any) -> Any:
        raise ImportError("smartscript-depot is required")
    def _depot_scan_artifact_findings(_content: str, *, file_label: str = "<inline>") -> list[dict[str, str]]:
        return []
    assert_valid_receipt = canonical_json_dumps = capture_substrate_manifest = check_airlock = check_intelligence_availability = compute_cache_key = compute_hmac_signature = dedup_fingerprint = detect_prompt_injection = diff_substrate_manifests = _depot_evaluate_candidate_amendment = _depot_evaluate_waiver = fence_untrusted_content = sign_receipt = verify_hmac_signature = verify_receipt = _unavail

_QUOTED_MOCK_RET_RE = re.compile(r"mock\w*\.return_value\s*=\s*(['\"][^'\"\n]+['\"])")

def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value

def _validate_non_negative_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value}")
    return result

def _validate_path_arg(value: Any, name: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise TypeError(f"{name} must be a str or Path, got {type(value).__name__}")
    raw = str(value)
    if isinstance(value, str) and not value.strip():
        raise ValueError(f"{name} must not be empty or whitespace")
    if "\x00" in raw:
        raise ValueError(f"{name} must not contain null bytes")
    return Path(value)

def scan_artifact_findings(content: str, *, file_label: str = "<inline>") -> list[dict[str, str]]:
    """Delegate to depot v0.2.2 scanner and catch quoted-literal mock tautologies."""
    if not isinstance(content, str):
        raise TypeError(f"content must be a str, got {type(content).__name__}")
    if not isinstance(file_label, str):
        raise TypeError(f"file_label must be a str, got {type(file_label).__name__}")
    findings = list(_depot_scan_artifact_findings(content, file_label=file_label))
    if not content:
        return findings
    lines, seen_refs = content.splitlines(), {f["ref"] for f in findings if f.get("mode") == "mock_tautology_test"}
    for m in _QUOTED_MOCK_RET_RE.finditer(content):
        if (ref := f"{file_label}:{(ln := content.count(chr(10), 0, m.start()) + 1)}") not in seen_refs and re.search(rf"\bassert\b[^\n]*==\s*{re.escape(m.group(1))}(?!\w)", content[m.end():]):
            findings.append({"mode": "mock_tautology_test", "ref": ref, "snippet": lines[ln - 1].strip()[:160]})
    return sorted(findings, key=lambda f: (f.get("mode", ""), f.get("ref", ""), f.get("snippet", "")))

PORTAL_URIS: dict[str, str] = {
    k: f"depot://constitution/constitution-{k}"
    for k in ("review", "drift", "amend", "evolve")
}
PORTAL_URI_ALIASES: dict[str, str] = {
    f"depot://constitution/{k}": v for k, v in PORTAL_URIS.items()
}


def resolve_portal_uri(uri_or_key: str) -> str:
    """Resolve a canonical key, canonical URI, or short alias to the canonical portal URI."""
    if not isinstance(uri_or_key, str) or not uri_or_key.strip():
        raise ValueError("uri_or_key must be a non-empty str")
    key = uri_or_key.strip()
    if key in PORTAL_URIS:
        return PORTAL_URIS[key]
    if key in PORTAL_URI_ALIASES:
        return PORTAL_URI_ALIASES[key]
    if key in PORTAL_URIS.values():
        return key
    raise ValueError(f"Unknown constitution portal URI or key: {uri_or_key!r}")


def persist_baseline_manifest(
    repo_root: Path | str,
    manifest_payload: Mapping[str, Any] | None = None,
) -> Path:
    """Atomically persist baseline ``.ops/substrate_manifest.json`` via ``fractalpus.fs_atomic``."""
    from fractalpus.fs_atomic import atomic_write_json

    root = _validate_path_arg(repo_root, "repo_root")
    mp = root / DEFAULT_MANIFEST_REL
    if mp.is_symlink():
        raise ConstitutionError(f"substrate manifest at {mp} must not be a symlink")
    payload = dict(manifest_payload) if manifest_payload is not None else build_substrate_manifest(root)
    atomic_write_json(mp, payload, indent=2, sort_keys=True)
    return mp
DEFAULT_DOCTRINE_REL, DEFAULT_PIN_REL = "docs/DOCTRINE.json", f".ops/{DEFAULT_PIN_FILENAME}"
DEFAULT_HMAC_ENV_VAR, _FALLBACK_HMAC_KEY = "FRACTALPUS_CONSTITUTION_HMAC_KEY", "fractalpus-constitution-local-hmac-key"
evaluate_waiver = _depot_evaluate_waiver

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _resolve_hmac_key(secret_key: str | None = None) -> str:
    if isinstance(secret_key, str) and secret_key.strip():
        return secret_key
    return os.environ.get(DEFAULT_HMAC_ENV_VAR, "").strip() or os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").strip() or _FALLBACK_HMAC_KEY

def _ignored_bypasses(content: str, env: Mapping[str, str] | None = None) -> list[str]:
    if not isinstance(content, str):
        raise TypeError(f"content must be a str, got {type(content).__name__}")
    if env is not None and not isinstance(env, Mapping):
        raise TypeError(f"env must be a Mapping or None, got {type(env).__name__}")
    src = os.environ if env is None else env
    return [tok for tok, hit in (("# allow-adhoc", "# allow-adhoc" in content.lower()), *((f"{k}=1", str(src.get(k, "")).strip() == "1") for k in ("FRACTALPUS_ALLOW_ADHOC", "SMARTSCRIPT_ALLOW_ADHOC"))) if hit]

def load_doctrine_text(repo_root: Path | str = ".") -> tuple[str, str]:
    """Load ``docs/DOCTRINE.json`` raw text and SHA-256 hash."""
    path = _validate_path_arg(repo_root, "repo_root") / DEFAULT_DOCTRINE_REL
    if path.is_symlink():
        raise ConstitutionError(f"doctrine file at {path} must not be a symlink")
    text = path.read_text(encoding="utf-8") if path.is_file() else "{}"
    return text, _sha256_text(text)

class FractalpusConstitutionKernel(ConstitutionKernel, ConstitutionalMixin):
    """Fractalpus adapter over upstream ``ConstitutionKernel`` and ``ConstitutionalMixin``."""
    def __init__(self, repo_root: Path | str = ".", *, pin_path: Path | str | None = None, max_depth: int = MAX_AUDIT_DEPTH) -> None:
        if not DEPOT_AVAILABLE:
            raise ImportError("smartscript-depot is required")
        self.repo_root = _validate_path_arg(repo_root, "repo_root")
        validated_pin = _validate_path_arg(pin_path, "pin_path") if pin_path is not None else self.repo_root / DEFAULT_PIN_REL
        if isinstance(max_depth, bool) or not isinstance(max_depth, int):
            raise TypeError(f"max_depth must be an int, got {type(max_depth).__name__}")
        if max_depth < 1:
            raise ValueError(f"max_depth must be >= 1, got {max_depth}")
        super().__init__(pin_path=validated_pin, max_depth=max_depth)
        self.constitution_text, self.doctrine_sha256 = load_doctrine_text(self.repo_root)
    def review_artifact(self, content: str, *, file_label: str = "<inline>", target_id: str | None = None, env: Mapping[str, str] | None = None, require_intelligence: bool = False, enforce_airlock: bool = True, secret_key: str | None = None) -> dict[str, Any]:
        if not isinstance(content, str):
            raise TypeError(f"content must be a str, got {type(content).__name__}")
        if not isinstance(file_label, str):
            raise TypeError(f"file_label must be a str, got {type(file_label).__name__}")
        if target_id is not None and not isinstance(target_id, str):
            raise TypeError(f"target_id must be a str or None, got {type(target_id).__name__}")
        if secret_key is not None and not isinstance(secret_key, str):
            raise TypeError(f"secret_key must be a str or None, got {type(secret_key).__name__}")
        if env is not None and not isinstance(env, Mapping):
            raise TypeError(f"env must be a Mapping or None, got {type(env).__name__}")
        t0 = time.perf_counter()
        with self.enter_audit_frame(target_id or file_label):
            if enforce_airlock:
                check_airlock(content)
            availability, findings = check_intelligence_availability(env), scan_artifact_findings(content, file_label=file_label)
            verdict_obj = ConstitutionalVerdictV1(verdict=AlignmentVerdict.INTELLIGENCE_UNAVAILABLE.value, g8_action="halt", constitution_sha256=self.doctrine_sha256, target_sha256=_sha256_text(content), provenance="intelligence_unavailable", evidence_refs=[], flattening_modes_detected=[], escalation_stage="none", ancestral_guidance="Set JEV_API_KEY or OPENROUTER_API_KEY for live semantic review.") if (not findings and require_intelligence and availability == "INTELLIGENCE_UNAVAILABLE") else self.check_constitutional_verdict(content, constitution=self.constitution_text, flattening_modes=list(dict.fromkeys(f["mode"] for f in findings)), evidence_refs=[f["ref"] for f in findings], provenance="s0_deterministic")
            return sign_receipt({"portal": PORTAL_URIS["review"], "target": file_label, "verdict": verdict_obj.to_dict(), "findings": findings, "intelligence_availability": availability, "ignored_bypasses": _ignored_bypasses(content, env), "fenced_preview": fence_untrusted_content(content[:200], label="artifact"), "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3), "constitution_sha256": self.doctrine_sha256, "target_sha256": _sha256_text(content)}, _resolve_hmac_key(secret_key))
    def evaluate_candidate_amendment(self, *, auditor_sha: str, candidate_sha: str, baseline_killed: Sequence[str], candidate_killed: Sequence[str], secret_key: str | None = None) -> dict[str, Any]:
        return super().evaluate_candidate_amendment(auditor_sha, candidate_sha, baseline_killed, candidate_killed, secret_key=_resolve_hmac_key(secret_key))

def run_constitution_review(content: str, *, repo_root: Path | str = ".", file_label: str = "<inline>", target_id: str | None = None, env: Mapping[str, str] | None = None, require_intelligence: bool = False, enforce_airlock: bool = True, secret_key: str | None = None) -> dict[str, Any]:
    return FractalpusConstitutionKernel(repo_root=repo_root).review_artifact(content, file_label=file_label, target_id=target_id, env=env, require_intelligence=require_intelligence, enforce_airlock=enforce_airlock, secret_key=secret_key)

def run_constitution_drift(*, prev_manifest: SubstrateManifestV1, curr_manifest: SubstrateManifestV1, history_calls: int = 0, sustained_hours: float = 0.0, cooldown_ledger: Mapping[str, str] | None = None, binding_id: str = "global", secret_key: str | None = None) -> dict[str, Any]:
    history_calls = _validate_non_negative_int(history_calls, "history_calls")
    sustained_hours = _validate_non_negative_finite_float(sustained_hours, "sustained_hours")
    if cooldown_ledger is not None and not isinstance(cooldown_ledger, Mapping):
        raise TypeError(f"cooldown_ledger must be a Mapping or None, got {type(cooldown_ledger).__name__}")
    if not isinstance(binding_id, str) or not binding_id.strip():
        raise ValueError("binding_id must be a non-empty str")
    t0, diff = time.perf_counter(), diff_substrate_manifests(prev_manifest, curr_manifest, history_calls=history_calls, sustained_hours=sustained_hours, cooldown_ledger=cooldown_ledger, binding_id=binding_id)
    return sign_receipt({"portal": PORTAL_URIS["drift"], "changed": diff.changed, "should_evolve": diff.should_evolve, "short_circuited": diff.short_circuited, "reasons": list(diff.reasons), "suppressed_by_cooldown": list(diff.suppressed_by_cooldown), "trigger_fingerprints": list(diff.trigger_fingerprints), "prev_sha256": prev_manifest.manifest_sha256, "curr_sha256": curr_manifest.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))

def run_constitution_amend(*, repo_root: Path | str = ".", pin_path: Path | str | None = None, auditor_sha: str, candidate_sha: str, baseline_killed: Sequence[str], candidate_killed: Sequence[str], secret_key: str | None = None) -> dict[str, Any]:
    return FractalpusConstitutionKernel(repo_root=repo_root, pin_path=pin_path).evaluate_candidate_amendment(auditor_sha=auditor_sha, candidate_sha=candidate_sha, baseline_killed=baseline_killed, candidate_killed=candidate_killed, secret_key=secret_key)

def run_constitution_evolve(repo_root: Path | str = ".", *, prev_manifest: SubstrateManifestV1 | None = None, curr_manifest: SubstrateManifestV1 | None = None, history_calls: int = 0, sustained_hours: float = 0.0, cooldown_ledger: Mapping[str, str] | None = None, binding_id: str = "global", secret_key: str | None = None) -> dict[str, Any]:
    if not DEPOT_AVAILABLE:
        raise ImportError("smartscript-depot is required")
    history_calls = _validate_non_negative_int(history_calls, "history_calls")
    sustained_hours = _validate_non_negative_finite_float(sustained_hours, "sustained_hours")
    if cooldown_ledger is not None and not isinstance(cooldown_ledger, Mapping):
        raise TypeError(f"cooldown_ledger must be a Mapping or None, got {type(cooldown_ledger).__name__}")
    if not isinstance(binding_id, str) or not binding_id.strip():
        raise ValueError("binding_id must be a non-empty str")
    t0, root = time.perf_counter(), _validate_path_arg(repo_root, "repo_root")
    mp = root / DEFAULT_MANIFEST_REL
    if mp.is_symlink():
        raise ConstitutionError(f"substrate manifest at {mp} must not be a symlink")
    if mp.is_file():
        try:
            loaded_manifest = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            raise ConstitutionError(f"malformed substrate manifest at {mp}: {exc}") from exc
        if not isinstance(loaded_manifest, dict):
            raise ConstitutionError(f"substrate manifest at {mp} must be a JSON object, got {type(loaded_manifest).__name__}")
        prev = prev_manifest or to_depot_substrate_manifest(loaded_manifest)
    else:
        baseline_dict = build_substrate_manifest(root)
        if prev_manifest is None:
            persist_baseline_manifest(root, baseline_dict)
        prev = prev_manifest or to_depot_substrate_manifest(baseline_dict)
    curr = curr_manifest or to_depot_substrate_manifest(build_substrate_manifest(root))
    if prev.manifest_sha256 == curr.manifest_sha256:
        return sign_receipt({"portal": PORTAL_URIS["evolve"], "status": "ok", "short_circuited": True, "llm_calls": 0, "changed": False, "should_evolve": False, "reasons": [], "proposals": [], "manifest_sha256": curr.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))
    diff = diff_substrate_manifests(prev, curr, history_calls=history_calls, sustained_hours=sustained_hours, cooldown_ledger=cooldown_ledger, binding_id=binding_id)
    fp_map = {diff.trigger_fingerprints[i] if i < len(diff.trigger_fingerprints) else dedup_fingerprint(binding_id, r, curr.manifest_sha256): r for i, r in enumerate(diff.reasons if diff.should_evolve else ())}
    proposals = [{"fingerprint": fp, "binding_id": binding_id, "reason": r, "action": "simplify_or_rebind_mechanism", "target_manifest_sha256": curr.manifest_sha256} for fp, r in sorted(fp_map.items())]
    return sign_receipt({"portal": PORTAL_URIS["evolve"], "status": "ok", "short_circuited": bool(diff.short_circuited), "llm_calls": 0, "changed": bool(diff.changed), "should_evolve": bool(diff.should_evolve), "reasons": list(diff.reasons), "suppressed_by_cooldown": list(diff.suppressed_by_cooldown), "trigger_fingerprints": list(diff.trigger_fingerprints), "proposals": proposals, "prev_sha256": prev.manifest_sha256, "curr_sha256": curr.manifest_sha256, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3)}, _resolve_hmac_key(secret_key))

class ConstitutionReviewSmartScript(SmartScript, ConstitutionalMixin):
    """Composable 3-gear SmartScript wrapper for ``depot://constitution/review``."""
    name, version, description = "constitution-review", "0.2.2", "Constitutional anti-flattening review bound to smartscript_depot v0.2.2"
    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(ctx, Mapping):
            raise TypeError(f"ctx must be a mapping, got {type(ctx).__name__}")
        inputs = ctx.get("inputs", {})
        if not isinstance(inputs, Mapping):
            raise TypeError(f"ctx['inputs'] must be a mapping, got {type(inputs).__name__}")
        if "content" in inputs and not isinstance(inputs["content"], str):
            raise TypeError(f"inputs['content'] must be a str, got {type(inputs['content']).__name__}")
        if "file_label" in inputs and not isinstance(inputs["file_label"], str):
            raise TypeError(f"inputs['file_label'] must be a str, got {type(inputs['file_label']).__name__}")
        content = inputs.get("content", "")
        file_label = inputs.get("file_label", "<inline>")
        return self.run_s0("constitution_s0_review", lambda: run_constitution_review(content, repo_root=self.repo_root, file_label=file_label, require_intelligence=bool(inputs.get("require_intelligence", False))), ctx=ctx)

def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint providing caller-independent JSON + HMAC receipts."""
    parser = argparse.ArgumentParser(prog="python -m fractalpus.smartscripts.constitution_kernel")
    sub = parser.add_subparsers(dest="command", required=True)
    p_rev, p_evo = sub.add_parser("review"), sub.add_parser("evolve")
    for flag, kw in (("--repo-root", {"default": "."}), ("--file", {"dest": "file_path"}), ("--text", {}), ("--label", {"default": "<inline>"}), ("--require-intelligence", {"action": "store_true"}), ("--no-airlock", {"action": "store_true"}), ("--secret-key", {})):
        p_rev.add_argument(flag, **kw)
    for flag, kw in (("--repo-root", {"default": "."}), ("--secret-key", {"default": None})):
        p_evo.add_argument(flag, **kw)
    args = parser.parse_args(argv)
    try:
        if args.command == "review":
            content = Path(args.file_path).read_text(encoding="utf-8") if args.file_path else (args.text if args.text is not None else sys.stdin.read())
            label = str(Path(args.file_path)) if (args.file_path and args.label == "<inline>") else args.label
            print(json.dumps(run_constitution_review(content, repo_root=args.repo_root, file_label=label, require_intelligence=bool(args.require_intelligence), enforce_airlock=not bool(args.no_airlock), secret_key=args.secret_key), sort_keys=True))
            return 0
        print(json.dumps(run_constitution_evolve(args.repo_root, secret_key=args.secret_key), sort_keys=True))
        return 0
    except ImportError as exc:
        print(json.dumps({"ok": False, "depot_available": False, "error_type": type(exc).__name__, "error": str(exc)}, sort_keys=True))
        return 1
    except (ConstitutionError, ValueError, TypeError, OSError) as exc:
        print(json.dumps({"ok": False, "depot_available": DEPOT_AVAILABLE, "error_type": type(exc).__name__, "error": str(exc)}, sort_keys=True))
        return 1

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["ALIGNMENT_VERDICTS", "DEFAULT_DOCTRINE_REL", "DEFAULT_HMAC_ENV_VAR", "DEFAULT_PIN_FILENAME", "DEFAULT_PIN_REL", "DEPOT_AVAILABLE", "MAX_AUDIT_DEPTH", "MAX_BINDING_TTL_DAYS", "MAX_WAIVER_TTL_HOURS", "PORTAL_URIS", "PORTAL_URI_ALIASES", "STACK_ENV_VAR", "AirlockViolationError", "AlignmentVerdict", "ConstitutionError", "ConstitutionKernel", "ConstitutionReviewSmartScript", "ConstitutionalAxiomV2", "ConstitutionalMixin", "ConstitutionalVerdictV1", "CycleDetectedError", "DepotSmartScript", "FractalpusConstitutionKernel", "MechanismBindingV2", "NMinus1ViolationError", "ReceiptVerificationError", "SubstrateDiffResult", "SubstrateManifestV1", "TemporalConstitutionError", "TemporalConstitutionV2", "WaiverUnauthorizedError", "assert_valid_receipt", "canonical_json_dumps", "capture_substrate_manifest", "check_airlock", "check_intelligence_availability", "compute_cache_key", "compute_hmac_signature", "dedup_fingerprint", "detect_prompt_injection", "diff_substrate_manifests", "evaluate_waiver", "fence_untrusted_content", "load_doctrine_text", "main", "persist_baseline_manifest", "resolve_portal_uri", "run_constitution_amend", "run_constitution_drift", "run_constitution_evolve", "run_constitution_review", "scan_artifact_findings", "sign_receipt", "verify_hmac_signature", "verify_receipt"]
