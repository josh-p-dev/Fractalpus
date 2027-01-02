"""Antigravity Bus ephemeral micro-agent adapter & failure-to-upgrade bridge.

Provides two composable organs for ``smartscript-depot`` without introducing any
``fractalpus`` imports inside ``SSDEPOT``:

1. :class:`BusEphemeralHarnessAdapter` — a ``ProcessInvokeClient``-compatible
   ``s2_5_harness`` backend wrapping ``fractalpus bus launch-sniper`` (or a
   read-only scout runner) with:
   - Explicit provenance tagging (``"s2_5_harness_live"`` or
     ``"intelligence_unavailable"`` — never silent fake ``"ALIGNED"``).
   - Airlock secret redaction prior to dispatch.
   - Privacy wall enforcement (``privacy="local_only"`` refuses remote/cloud-backed
     ephemeral harnesses).

2. Automatic failure-to-upgrade routing (:func:`route_failure_to_upgrade`):
   - **S0:** capture failure signature, exit code, and airlock-redacted output.
   - **S1:** classify failure category via an injected/live S1 client, or return
     explicit ``"intelligence_unavailable"``.
   - **S2 / S2.5:** synthesize a structured patch request and optionally invoke
     the ephemeral harness adapter followed by a sterile verification hook.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "DEFAULT_DEGRADED_PACKS",
    "DEFAULT_SUMMARY_CHARS",
    "PROVENANCE_HARNESS_LIVE",
    "PROVENANCE_INTEL_UNAVAILABLE",
    "PROVENANCE_S0_DETERMINISTIC",
    "PROVENANCE_S1_JEV_LIVE",
    "BusEphemeralHarnessAdapter",
    "FailureSignature",
    "HarnessReceipt",
    "PackHealthReceipt",
    "UpgradeClassification",
    "UpgradeRouteResult",
    "auto_recover_degraded_pack",
    "capture_failure_signature",
    "check_privacy_policy",
    "classify_failure_s1",
    "create_bus_harness_adapter",
    "diagnose_degraded_packs",
    "diagnose_pack_health",
    "dispatch_depot_uri",
    "route_failure_to_upgrade",
    "scrub_airlock_payload",
]

PROVENANCE_S0_DETERMINISTIC: str = "s0_deterministic"
PROVENANCE_S1_JEV_LIVE: str = "s1_jev_live"
PROVENANCE_HARNESS_LIVE: str = "s2_5_harness_live"
PROVENANCE_INTEL_UNAVAILABLE: str = "intelligence_unavailable"

DEFAULT_DEGRADED_PACKS: frozenset[str] = frozenset(
    {"blood-check", "blood-test", "retire-and-prune"}
)
DEFAULT_SUMMARY_CHARS: int = 800

_FALLBACK_PROVENANCE_SUFFIX: str = "_deterministic_fallback"

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_openrouter_key", re.compile(r"\bsk-(?:or-v1-|proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=]{16,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "secret_env_assignment",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL)[A-Z0-9_]*)\s*=\s*([^\s'\"`]{8,})"
        ),
    ),
)

CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

ProcessRunner = Callable[[list[str], str, float], tuple[int, str, str]]
S1ClassifierClient = Callable[["FailureSignature"], Mapping[str, Any]]
SterileVerifier = Callable[[dict[str, Any]], bool]


def _summarize_text(text: str, *, limit: int = DEFAULT_SUMMARY_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}...[truncated {len(cleaned) - limit} chars]"


def _safe_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def scrub_airlock_payload(text: str) -> tuple[str, list[str]]:
    """Redact credentials and tokens before dispatching to any external harness.

    Returns ``(redacted_text, finding_names)`` where ``finding_names`` lists
    each distinct secret pattern matched.
    """
    redacted = text
    findings: list[str] = []

    for name, pattern in _SECRET_PATTERNS:
        if not pattern.search(redacted):
            continue
        findings.append(name)
        if name == "bearer_token":
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        elif name == "secret_env_assignment":
            redacted = pattern.sub(r"\1=[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)

    return redacted, findings


def check_privacy_policy(privacy: str, *, is_local: bool) -> tuple[bool, str | None]:
    """Validate whether a harness invocation satisfies the requested privacy mode."""
    normalized = (privacy or "standard").strip().lower()
    if normalized == "local_only" and not is_local:
        return (
            False,
            "privacy='local_only' forbids remote/cloud-backed ephemeral harness execution",
        )
    return True, None


@dataclass(frozen=True)
class HarnessReceipt:
    """Structured receipt returned by :class:`BusEphemeralHarnessAdapter`."""

    ok: bool
    exit_code: int
    wall_ms: float
    stdout_summary: str
    stderr_summary: str
    harness: str
    provenance: str
    airlock_findings: tuple[str, ...] = field(default_factory=tuple)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "wall_ms": round(self.wall_ms, 2),
            "stdout_summary": self.stdout_summary,
            "stderr_summary": self.stderr_summary,
            "harness": self.harness,
            "provenance": self.provenance,
            "airlock_findings": list(self.airlock_findings),
            "reason": self.reason,
        }


def _default_subprocess_runner(
    argv: list[str],
    input_text: str,
    timeout_s: float,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout_s,
        check=False,
        shell=False,
        creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


class BusEphemeralHarnessAdapter:
    """``ProcessInvokeClient``-compatible adapter for Antigravity Bus micro-agents.

    Registers an ephemeral ``fractalpus bus launch-sniper`` (or read-only scout)
    as an ``s2_5_harness`` backend without coupling ``SSDEPOT`` to ``fractalpus``.
    """

    def __init__(
        self,
        *,
        harness_name: str = "antigravity_bus_sniper",
        is_local: bool = False,
        command_bin: str = "fractalpus",
        default_mode: str = "sniper",
        default_timeout_s: float = 60.0,
        runner: ProcessRunner | None = None,
        block_on_airlock_findings: bool = False,
    ) -> None:
        self.harness_name = harness_name
        self.is_local = is_local
        self.command_bin = command_bin
        self.default_mode = default_mode
        self.default_timeout_s = default_timeout_s
        self._runner = runner
        self.block_on_airlock_findings = block_on_airlock_findings

    def _build_argv(
        self,
        *,
        mode: str,
        extra_args: Sequence[str] | None = None,
    ) -> list[str]:
        subcommand = "launch-sniper" if mode == "sniper" else "launch-one"
        argv = [self.command_bin, "bus", subcommand, "--ephemeral"]
        if mode != "sniper":
            argv.extend(["--role", "scout", "--read-only"])
        if extra_args:
            argv.extend(extra_args)
        return argv

    def _resolve_runner(self) -> tuple[ProcessRunner | None, str | None]:
        if self._runner is not None:
            return self._runner, None
        resolved = shutil.which(self.command_bin)
        if not resolved:
            return None, f"harness executable not found on PATH: {self.command_bin}"
        return _default_subprocess_runner, None

    def invoke(
        self,
        prompt: str,
        *,
        payload: Mapping[str, Any] | None = None,
        privacy: str = "standard",
        mode: str | None = None,
        timeout_s: float | None = None,
        extra_args: Sequence[str] | None = None,
    ) -> HarnessReceipt:
        """Invoke the ephemeral bus micro-agent with airlock and privacy checks."""
        started = time.perf_counter()

        allowed, policy_reason = check_privacy_policy(privacy, is_local=self.is_local)
        if not allowed:
            return HarnessReceipt(
                ok=False,
                exit_code=126,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=policy_reason or "privacy policy refused invocation",
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                reason=policy_reason,
            )

        raw_input = prompt
        if payload:
            raw_input = f"{prompt}\n\n{payload}"
        scrubbed_input, findings = scrub_airlock_payload(raw_input)
        if findings and self.block_on_airlock_findings:
            reason = f"airlock blocked dispatch due to secret patterns: {', '.join(findings)}"
            return HarnessReceipt(
                ok=False,
                exit_code=126,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=reason,
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=reason,
            )

        runner, unavailable_reason = self._resolve_runner()
        if runner is None:
            return HarnessReceipt(
                ok=False,
                exit_code=127,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=unavailable_reason or "harness runner unavailable",
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=unavailable_reason,
            )

        argv = self._build_argv(mode=mode or self.default_mode, extra_args=extra_args)
        eff_timeout = self.default_timeout_s if timeout_s is None else timeout_s

        try:
            exit_code, stdout_raw, stderr_raw = runner(argv, scrubbed_input, eff_timeout)
        except subprocess.TimeoutExpired:
            wall_ms = (time.perf_counter() - started) * 1000.0
            msg = f"harness timed out after {eff_timeout}s"
            return HarnessReceipt(
                ok=False,
                exit_code=124,
                wall_ms=wall_ms,
                stdout_summary="",
                stderr_summary=msg,
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=msg,
            )
        except OSError as exc:
            wall_ms = (time.perf_counter() - started) * 1000.0
            msg = f"harness execution error: {exc}"
            return HarnessReceipt(
                ok=False,
                exit_code=127,
                wall_ms=wall_ms,
                stdout_summary="",
                stderr_summary=msg,
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=msg,
            )

        wall_ms = (time.perf_counter() - started) * 1000.0
        redacted_stdout, _ = scrub_airlock_payload(stdout_raw)
        redacted_stderr, _ = scrub_airlock_payload(stderr_raw)
        return HarnessReceipt(
            ok=exit_code == 0,
            exit_code=exit_code,
            wall_ms=wall_ms,
            stdout_summary=_summarize_text(redacted_stdout),
            stderr_summary=_summarize_text(redacted_stderr),
            harness=self.harness_name,
            provenance=PROVENANCE_HARNESS_LIVE,
            airlock_findings=tuple(findings),
        )

    def invoke_process(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
        privacy: str = "standard",
        input_text: str = "",
    ) -> dict[str, Any]:
        """``ProcessInvokeClient`` duck-typed entry point returning a dict receipt."""
        _ = env
        started = time.perf_counter()
        allowed, policy_reason = check_privacy_policy(privacy, is_local=self.is_local)
        if not allowed:
            return HarnessReceipt(
                ok=False,
                exit_code=126,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=policy_reason or "privacy policy refused invocation",
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                reason=policy_reason,
            ).to_dict()

        scrubbed_input, findings = scrub_airlock_payload(input_text)
        if findings and self.block_on_airlock_findings:
            reason = f"airlock blocked dispatch due to secret patterns: {', '.join(findings)}"
            return HarnessReceipt(
                ok=False,
                exit_code=126,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=reason,
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=reason,
            ).to_dict()

        runner, unavailable_reason = self._resolve_runner()
        if runner is None:
            return HarnessReceipt(
                ok=False,
                exit_code=127,
                wall_ms=(time.perf_counter() - started) * 1000.0,
                stdout_summary="",
                stderr_summary=unavailable_reason or "harness runner unavailable",
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=unavailable_reason,
            ).to_dict()

        eff_timeout = self.default_timeout_s if timeout_s is None else timeout_s
        try:
            exit_code, stdout_raw, stderr_raw = runner(list(argv), scrubbed_input, eff_timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            wall_ms = (time.perf_counter() - started) * 1000.0
            msg = str(exc)
            return HarnessReceipt(
                ok=False,
                exit_code=124 if isinstance(exc, subprocess.TimeoutExpired) else 127,
                wall_ms=wall_ms,
                stdout_summary="",
                stderr_summary=_summarize_text(msg),
                harness=self.harness_name,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
                airlock_findings=tuple(findings),
                reason=msg,
            ).to_dict()

        wall_ms = (time.perf_counter() - started) * 1000.0
        redacted_stdout, _ = scrub_airlock_payload(stdout_raw)
        redacted_stderr, _ = scrub_airlock_payload(stderr_raw)
        return HarnessReceipt(
            ok=exit_code == 0,
            exit_code=exit_code,
            wall_ms=wall_ms,
            stdout_summary=_summarize_text(redacted_stdout),
            stderr_summary=_summarize_text(redacted_stderr),
            harness=self.harness_name,
            provenance=PROVENANCE_HARNESS_LIVE,
            airlock_findings=tuple(findings),
        ).to_dict()

    def __call__(self, prompt: str, **kwargs: Any) -> HarnessReceipt:
        return self.invoke(prompt, **kwargs)


def create_bus_harness_adapter(
    *,
    harness_name: str = "antigravity_bus_sniper",
    is_local: bool = False,
    command_bin: str | None = None,
    default_mode: str = "sniper",
    default_timeout_s: float = 60.0,
    runner: ProcessRunner | None = None,
    block_on_airlock_findings: bool = False,
) -> BusEphemeralHarnessAdapter:
    """Factory creating a configured :class:`BusEphemeralHarnessAdapter`."""
    resolved_bin = command_bin or os.environ.get("FRACTALPUS_BIN", "fractalpus")
    return BusEphemeralHarnessAdapter(
        harness_name=harness_name,
        is_local=is_local,
        command_bin=resolved_bin,
        default_mode=default_mode,
        default_timeout_s=default_timeout_s,
        runner=runner,
        block_on_airlock_findings=block_on_airlock_findings,
    )


@dataclass(frozen=True)
class FailureSignature:
    """S0-captured failure signature for a SmartScript receipt."""

    pack_id: str
    exit_code: int
    provenance: str
    error_summary: str
    stdout_summary: str
    stderr_summary: str
    is_degraded: bool
    fallback_count: int
    signature_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "exit_code": self.exit_code,
            "provenance": self.provenance,
            "error_summary": self.error_summary,
            "stdout_summary": self.stdout_summary,
            "stderr_summary": self.stderr_summary,
            "is_degraded": self.is_degraded,
            "fallback_count": self.fallback_count,
            "signature_hash": self.signature_hash,
        }


@dataclass(frozen=True)
class UpgradeClassification:
    """S1 classification output for a SmartScript failure signature."""

    category: str
    confidence: float
    provenance: str
    rationale: str
    recommended_tier: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "confidence": round(self.confidence, 4),
            "provenance": self.provenance,
            "rationale": self.rationale,
            "recommended_tier": self.recommended_tier,
        }


@dataclass(frozen=True)
class UpgradeRouteResult:
    """End-to-end result of :func:`route_failure_to_upgrade`."""

    triggered: bool
    reason: str
    signature: FailureSignature
    classification: UpgradeClassification | None = None
    patch_request: dict[str, Any] | None = None
    harness_receipt: HarnessReceipt | None = None
    sterile_verified: bool | None = None
    provenance: str = PROVENANCE_S0_DETERMINISTIC

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "reason": self.reason,
            "signature": self.signature.to_dict(),
            "classification": self.classification.to_dict() if self.classification else None,
            "patch_request": self.patch_request,
            "harness_receipt": self.harness_receipt.to_dict() if self.harness_receipt else None,
            "sterile_verified": self.sterile_verified,
            "provenance": self.provenance,
        }


def capture_failure_signature(
    receipt: Mapping[str, Any],
    *,
    pack_id: str | None = None,
    fallback_count: int = 0,
    degraded_packs: frozenset[str] = DEFAULT_DEGRADED_PACKS,
) -> FailureSignature:
    """S0: extract a redacted, deterministic failure signature from a receipt."""
    resolved_pack = str(
        pack_id
        or receipt.get("skill_id")
        or receipt.get("pack_id")
        or receipt.get("script_id")
        or receipt.get("plan_id")
        or receipt.get("name")
        or "unknown"
    ).strip() or "unknown"
    exit_code = _safe_int(receipt.get("exit_code", 0), default=1)
    provenance = str(receipt.get("provenance") or "")
    raw_error = str(receipt.get("error") or receipt.get("stderr") or "")
    raw_stdout = str(receipt.get("stdout") or "")
    raw_stderr = str(receipt.get("stderr") or "")

    redacted_error, _ = scrub_airlock_payload(raw_error)
    redacted_stdout, _ = scrub_airlock_payload(raw_stdout)
    redacted_stderr, _ = scrub_airlock_payload(raw_stderr)

    error_summary = _summarize_text(redacted_error)
    stdout_summary = _summarize_text(redacted_stdout)
    stderr_summary = _summarize_text(redacted_stderr)

    status = str(receipt.get("status") or "").lower()
    is_fallback = provenance.endswith(_FALLBACK_PROVENANCE_SUFFIX)
    ok_flag = receipt.get("ok")
    has_passing_live_probe = (
        ok_flag is True
        and exit_code == 0
        and status not in {"error", "failed", "degraded", "violation"}
        and not is_fallback
        and fallback_count <= 0
    )
    is_degraded = (
        (resolved_pack in degraded_packs and not has_passing_live_probe)
        or ok_flag is False
        or exit_code != 0
        or status in {"error", "failed", "degraded", "violation"}
        or is_fallback
        or fallback_count > 0
    )

    digest_input = f"{resolved_pack}|{exit_code}|{provenance}|{error_summary}"
    signature_hash = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:16]

    return FailureSignature(
        pack_id=resolved_pack,
        exit_code=exit_code,
        provenance=provenance,
        error_summary=error_summary,
        stdout_summary=stdout_summary,
        stderr_summary=stderr_summary,
        is_degraded=is_degraded,
        fallback_count=max(0, fallback_count),
        signature_hash=signature_hash,
    )


def classify_failure_s1(
    signature: FailureSignature,
    *,
    s1_client: S1ClassifierClient | None = None,
) -> UpgradeClassification:
    """S1: classify a failure signature using an injected/live S1 client.

    Never fabricates a silent ``"ALIGNED"`` result when no S1 client is
    available; returns ``provenance="intelligence_unavailable"`` explicitly.
    """
    if s1_client is None:
        return UpgradeClassification(
            category="intelligence_unavailable",
            confidence=0.0,
            provenance=PROVENANCE_INTEL_UNAVAILABLE,
            rationale="no S1 classifier client configured",
            recommended_tier="s2_5_harness",
        )

    try:
        raw = s1_client(signature)
    except Exception as exc:  # noqa: BLE001
        return UpgradeClassification(
            category="intelligence_unavailable",
            confidence=0.0,
            provenance=PROVENANCE_INTEL_UNAVAILABLE,
            rationale=f"S1 classifier call failed: {exc}",
            recommended_tier="s2_5_harness",
        )

    category = str(raw.get("category") or "intelligence_unavailable")
    confidence = float(raw.get("confidence", 0.0) or 0.0)
    provenance = str(raw.get("provenance") or PROVENANCE_S1_JEV_LIVE)
    rationale = str(raw.get("rationale") or "")
    recommended_tier = str(
        raw.get("recommended_tier")
        or ("retry" if category == "transient" else "s2_5_harness")
    )
    return UpgradeClassification(
        category=category,
        confidence=confidence,
        provenance=provenance,
        rationale=rationale,
        recommended_tier=recommended_tier,
    )


def _should_trigger_upgrade(
    signature: FailureSignature,
    *,
    degraded_packs: frozenset[str],
    fallback_threshold: int,
) -> tuple[bool, str]:
    if signature.pack_id in degraded_packs:
        return True, f"pack '{signature.pack_id}' is in degraded watch list"
    if signature.fallback_count >= fallback_threshold:
        return (
            True,
            f"pack '{signature.pack_id}' hit {signature.fallback_count} deterministic fallbacks",
        )
    if signature.provenance.endswith(_FALLBACK_PROVENANCE_SUFFIX):
        return True, f"pack '{signature.pack_id}' returned fallback provenance '{signature.provenance}'"
    if signature.is_degraded:
        return True, f"pack '{signature.pack_id}' reported degraded/failing receipt (exit={signature.exit_code})"
    return False, f"pack '{signature.pack_id}' healthy"


def route_failure_to_upgrade(
    receipt: Mapping[str, Any],
    *,
    pack_id: str | None = None,
    fallback_count: int = 0,
    fallback_threshold: int = 2,
    degraded_packs: frozenset[str] = DEFAULT_DEGRADED_PACKS,
    s1_client: S1ClassifierClient | None = None,
    harness_adapter: BusEphemeralHarnessAdapter | None = None,
    sterile_verifier: SterileVerifier | None = None,
    privacy: str = "standard",
) -> UpgradeRouteResult:
    """Route degraded/failing SmartScript receipts through S0 -> S1 -> S2/S2.5.

    Returns an :class:`UpgradeRouteResult` with honest provenance at every tier
    and never emits a silent fake ``"ALIGNED"`` verdict.
    """
    signature = capture_failure_signature(
        receipt,
        pack_id=pack_id,
        fallback_count=fallback_count,
        degraded_packs=degraded_packs,
    )
    triggered, reason = _should_trigger_upgrade(
        signature,
        degraded_packs=degraded_packs,
        fallback_threshold=fallback_threshold,
    )
    if not triggered:
        return UpgradeRouteResult(
            triggered=False,
            reason=reason,
            signature=signature,
            provenance=PROVENANCE_S0_DETERMINISTIC,
        )

    classification = classify_failure_s1(signature, s1_client=s1_client)
    patch_request: dict[str, Any] = {
        "schema": "smartscript_upgrade_request.v1",
        "pack_id": signature.pack_id,
        "signature_hash": signature.signature_hash,
        "category": classification.category,
        "recommended_tier": classification.recommended_tier,
        "error_summary": signature.error_summary,
        "stderr_summary": signature.stderr_summary,
    }

    harness_receipt: HarnessReceipt | None = None
    sterile_verified: bool | None = None
    provenance = classification.provenance

    if harness_adapter is not None and classification.recommended_tier != "retry":
        prompt = (
            f"Upgrade degraded SmartScript '{signature.pack_id}' "
            f"(category={classification.category}, exit={signature.exit_code}). "
            f"Error: {signature.error_summary}"
        )
        harness_receipt = harness_adapter.invoke(
            prompt,
            payload=patch_request,
            privacy=privacy,
        )
        provenance = harness_receipt.provenance
        if harness_receipt.ok and sterile_verifier is not None:
            sterile_verified = bool(
                sterile_verifier(
                    {
                        "pack_id": signature.pack_id,
                        "patch_request": patch_request,
                        "harness_receipt": harness_receipt.to_dict(),
                    }
                )
            )

    return UpgradeRouteResult(
        triggered=True,
        reason=reason,
        signature=signature,
        classification=classification,
        patch_request=patch_request,
        harness_receipt=harness_receipt,
        sterile_verified=sterile_verified,
        provenance=provenance,
    )


@dataclass(frozen=True)
class PackHealthReceipt:
    """Structured diagnostic health receipt for a SmartScript pack."""

    pack_id: str
    status: str
    is_degraded: bool
    root_cause: str
    recommended_action: str
    exit_code: int
    provenance: str
    airlock_findings: tuple[str, ...] = field(default_factory=tuple)
    signature_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "status": self.status,
            "is_degraded": self.is_degraded,
            "root_cause": self.root_cause,
            "recommended_action": self.recommended_action,
            "exit_code": self.exit_code,
            "provenance": self.provenance,
            "airlock_findings": list(self.airlock_findings),
            "signature_hash": self.signature_hash,
        }


def diagnose_pack_health(
    pack_id: str,
    *,
    probe_receipt: Mapping[str, Any] | None = None,
    degraded_packs: frozenset[str] = DEFAULT_DEGRADED_PACKS,
    fallback_count: int = 0,
) -> PackHealthReceipt:
    """Inspect a SmartScript pack and emit an honest, actionable health receipt.

    Never fabricates a ``"healthy"`` status when a pack is missing probe
    evidence or appears in ``degraded_packs``.
    """
    if probe_receipt is None:
        if pack_id in degraded_packs:
            return PackHealthReceipt(
                pack_id=pack_id,
                status="degraded",
                is_degraded=True,
                root_cause=f"pack '{pack_id}' is in degraded watch list with no live probe receipt",
                recommended_action="run_probe_and_route_to_upgrade",
                exit_code=1,
                provenance=PROVENANCE_INTEL_UNAVAILABLE,
            )
        return PackHealthReceipt(
            pack_id=pack_id,
            status="unavailable",
            is_degraded=True,
            root_cause=f"no probe receipt available for pack '{pack_id}'",
            recommended_action="supply_probe_receipt",
            exit_code=127,
            provenance=PROVENANCE_INTEL_UNAVAILABLE,
        )

    raw_error = str(probe_receipt.get("error") or probe_receipt.get("stderr") or "")
    _, airlock_findings = scrub_airlock_payload(raw_error)
    signature = capture_failure_signature(
        probe_receipt,
        pack_id=pack_id,
        fallback_count=fallback_count,
        degraded_packs=degraded_packs,
    )

    if signature.is_degraded:
        reasons: list[str] = []
        if pack_id in degraded_packs:
            reasons.append("listed in degraded watch list")
        if signature.exit_code != 0:
            reasons.append(f"exit_code={signature.exit_code}")
        if signature.fallback_count > 0:
            reasons.append(f"fallback_count={signature.fallback_count}")
        if signature.provenance.endswith(_FALLBACK_PROVENANCE_SUFFIX):
            reasons.append(f"fallback provenance '{signature.provenance}'")
        if signature.error_summary:
            reasons.append(f"error={signature.error_summary}")
        root_cause = "; ".join(reasons) if reasons else "degraded receipt detected"
        return PackHealthReceipt(
            pack_id=pack_id,
            status="degraded",
            is_degraded=True,
            root_cause=root_cause,
            recommended_action="route_failure_to_upgrade",
            exit_code=signature.exit_code if signature.exit_code != 0 else 1,
            provenance=signature.provenance or PROVENANCE_S0_DETERMINISTIC,
            airlock_findings=tuple(airlock_findings),
            signature_hash=signature.signature_hash,
        )

    return PackHealthReceipt(
        pack_id=pack_id,
        status="healthy",
        is_degraded=False,
        root_cause="",
        recommended_action="none",
        exit_code=0,
        provenance=signature.provenance or PROVENANCE_S0_DETERMINISTIC,
        airlock_findings=tuple(airlock_findings),
        signature_hash=signature.signature_hash,
    )


def diagnose_degraded_packs(
    pack_ids: Sequence[str] | None = None,
    *,
    probe_receipts: Mapping[str, Mapping[str, Any]] | None = None,
    degraded_packs: frozenset[str] = DEFAULT_DEGRADED_PACKS,
) -> list[PackHealthReceipt]:
    """Run diagnostic health checks across ``pack_ids`` or ``degraded_packs``."""
    targets = sorted(pack_ids) if pack_ids is not None else sorted(degraded_packs)
    receipts = probe_receipts or {}
    return [
        diagnose_pack_health(
            pack_id,
            probe_receipt=receipts.get(pack_id),
            degraded_packs=degraded_packs,
        )
        for pack_id in targets
    ]


def auto_recover_degraded_pack(
    pack_id: str,
    *,
    probe_receipt: Mapping[str, Any] | None = None,
    fallback_count: int = 0,
    fallback_threshold: int = 1,
    degraded_packs: frozenset[str] = DEFAULT_DEGRADED_PACKS,
    s1_client: S1ClassifierClient | None = None,
    harness_adapter: BusEphemeralHarnessAdapter | None = None,
    sterile_verifier: SterileVerifier | None = None,
    privacy: str = "standard",
) -> dict[str, Any]:
    """Diagnose a SmartScript pack and route degraded packs through self-healing.

    Reuses :func:`route_failure_to_upgrade`, airlock secret redaction, and
    privacy policy checks. Reports ``recovered=True`` only when the harness
    succeeds and any configured ``sterile_verifier`` passes.
    """
    health = diagnose_pack_health(
        pack_id,
        probe_receipt=probe_receipt,
        degraded_packs=degraded_packs,
        fallback_count=fallback_count,
    )
    if not health.is_degraded:
        return {
            "pack_id": pack_id,
            "recovered": False,
            "recovery_attempted": False,
            "health": health.to_dict(),
            "upgrade_result": None,
            "provenance": health.provenance,
        }

    effective_receipt: Mapping[str, Any] = (
        probe_receipt
        if probe_receipt is not None
        else {
            "pack_id": pack_id,
            "ok": False,
            "exit_code": health.exit_code,
            "error": health.root_cause,
            "provenance": health.provenance,
        }
    )
    upgrade_result = route_failure_to_upgrade(
        effective_receipt,
        pack_id=pack_id,
        fallback_count=fallback_count,
        fallback_threshold=fallback_threshold,
        degraded_packs=degraded_packs,
        s1_client=s1_client,
        harness_adapter=harness_adapter,
        sterile_verifier=sterile_verifier,
        privacy=privacy,
    )
    harness_ok = (
        upgrade_result.harness_receipt is not None and upgrade_result.harness_receipt.ok
    )
    verifier_ok = sterile_verifier is None or upgrade_result.sterile_verified is True
    recovered = harness_ok and verifier_ok
    return {
        "pack_id": pack_id,
        "recovered": recovered,
        "recovery_attempted": upgrade_result.triggered,
        "health": health.to_dict(),
        "upgrade_result": upgrade_result.to_dict(),
        "provenance": upgrade_result.provenance,
    }


def _scrub_value_recursive(value: Any, findings: list[str]) -> Any:
    """Recursively redact secrets inside JSON-like containers."""
    if isinstance(value, str):
        redacted, found = scrub_airlock_payload(value)
        for name in found:
            if name not in findings:
                findings.append(name)
        return redacted
    if isinstance(value, Mapping):
        return {str(k): _scrub_value_recursive(v, findings) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value_recursive(item, findings) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value_recursive(item, findings) for item in value]
    return value


def dispatch_depot_uri(
    uri: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = False,
    harness_adapter: BusEphemeralHarnessAdapter | None = None,
    privacy: str = "standard",
) -> dict[str, Any]:
    """Dispatch a ``depot://`` URI through airlock scrubbing and privacy checks.

    - ``depot://context/descend`` delegates to
      ``fractalpus.bridges.ssdepot_client.descend_context`` when available.
    - General ``depot://<pack_or_path>`` delegates to
      ``fractalpus.bridges.ssdepot_client.run_depot_pack``, or to
      ``harness_adapter.invoke`` when ``harness_adapter`` is explicitly passed
      or ``inputs["mode"] == "harness"``.
    """
    raw_uri = uri if isinstance(uri, str) else str(uri)
    normalized_uri = raw_uri.strip()
    if not normalized_uri.startswith("depot://"):
        return {
            "ok": False,
            "uri": normalized_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": [],
            "error": f"invalid depot URI (must start with 'depot://'): {raw_uri!r}",
        }

    findings: list[str] = []
    scrubbed_uri, uri_findings = scrub_airlock_payload(normalized_uri)
    for name in uri_findings:
        if name not in findings:
            findings.append(name)

    raw_inputs = dict(inputs) if isinstance(inputs, Mapping) else {}
    scrubbed_inputs = _scrub_value_recursive(raw_inputs, findings)
    mode = str(scrubbed_inputs.get("mode") or "").strip().lower()
    use_harness = mode == "harness" or (
        harness_adapter is not None and scrubbed_uri != "depot://context/descend"
    )

    is_local = (
        bool(harness_adapter.is_local)
        if use_harness and harness_adapter is not None
        else (not use_harness)
    )
    allowed, policy_reason = check_privacy_policy(privacy, is_local=is_local)
    if not allowed:
        return {
            "ok": False,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "error": policy_reason or "privacy policy refused invocation",
        }

    if use_harness:
        if harness_adapter is None:
            return {
                "ok": False,
                "uri": scrubbed_uri,
                "provenance": PROVENANCE_INTEL_UNAVAILABLE,
                "dry_run": bool(dry_run),
                "airlock_findings": findings,
                "error": "harness_adapter is required when mode='harness'",
            }
        payload_for_harness = dict(scrubbed_inputs)
        if dry_run:
            payload_for_harness.setdefault("dry_run", True)
        receipt = harness_adapter.invoke(
            f"dispatch {scrubbed_uri}",
            payload=payload_for_harness,
            privacy=privacy,
        )
        merged_findings = list(findings)
        for name in receipt.airlock_findings:
            if name not in merged_findings:
                merged_findings.append(name)
        response: dict[str, Any] = {
            "ok": bool(receipt.ok),
            "uri": scrubbed_uri,
            "provenance": receipt.provenance,
            "dry_run": bool(dry_run),
            "airlock_findings": merged_findings,
            "result": receipt.to_dict(),
        }
        if not receipt.ok:
            response["error"] = (
                receipt.reason
                or receipt.stderr_summary
                or "harness dispatch failed"
            )
        return response

    try:
        from fractalpus.bridges import ssdepot_client
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "error": f"ssdepot_client unavailable: {exc}",
        }

    if scrubbed_uri == "depot://context/descend":
        descend_fn = getattr(ssdepot_client, "descend_context", None)
        if not callable(descend_fn):
            return {
                "ok": False,
                "uri": scrubbed_uri,
                "provenance": PROVENANCE_INTEL_UNAVAILABLE,
                "dry_run": bool(dry_run),
                "airlock_findings": findings,
                "error": "ssdepot_client.descend_context is unavailable",
            }
        query = str(scrubbed_inputs.get("query") or "architecture invariants")
        path = scrubbed_inputs.get("path")
        allowed_scopes = scrubbed_inputs.get("allowed_scopes")
        max_tokens = scrubbed_inputs.get("max_tokens")
        try:
            raw_result = descend_fn(
                query,
                path=path,
                allowed_scopes=allowed_scopes,
                max_tokens=max_tokens,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "uri": scrubbed_uri,
                "provenance": PROVENANCE_INTEL_UNAVAILABLE,
                "dry_run": bool(dry_run),
                "airlock_findings": findings,
                "error": f"{type(exc).__name__}: {exc}",
            }
        res_dict = dict(raw_result) if isinstance(raw_result, Mapping) else {"value": raw_result}
        ok = bool(res_dict.get("ok", False))
        response = {
            "ok": ok,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_S0_DETERMINISTIC if ok else PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "result": json.loads(json.dumps(res_dict, default=str)),
        }
        if not ok:
            response["error"] = str(
                res_dict.get("error") or res_dict.get("missing_hint") or "descend_context failed"
            )
        return response

    target = scrubbed_uri.removeprefix("depot://").strip("/")
    if not target:
        return {
            "ok": False,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "error": "depot URI must specify a pack or path after 'depot://'",
        }

    run_fn = getattr(ssdepot_client, "run_depot_pack", None)
    if not callable(run_fn):
        return {
            "ok": False,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "error": "ssdepot_client.run_depot_pack is unavailable",
        }
    try:
        raw_result = run_fn(target, scrubbed_inputs, dry_run=bool(dry_run))
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "uri": scrubbed_uri,
            "provenance": PROVENANCE_INTEL_UNAVAILABLE,
            "dry_run": bool(dry_run),
            "airlock_findings": findings,
            "error": f"{type(exc).__name__}: {exc}",
        }
    res_dict = dict(raw_result) if isinstance(raw_result, Mapping) else {"value": raw_result}
    ok = bool(res_dict.get("ok", False))
    response = {
        "ok": ok,
        "uri": scrubbed_uri,
        "provenance": PROVENANCE_S0_DETERMINISTIC if ok else PROVENANCE_INTEL_UNAVAILABLE,
        "dry_run": bool(dry_run),
        "airlock_findings": findings,
        "result": json.loads(json.dumps(res_dict, default=str)),
    }
    if not ok:
        response["error"] = str(
            res_dict.get("error") or res_dict.get("missing_hint") or "run_depot_pack failed"
        )
    return response
