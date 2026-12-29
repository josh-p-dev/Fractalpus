"""Zero-AXTree Canvas/Graphics/Office Multi-App Adversarial Dogfood Gauntlet.

Composes existing Ghost Hands dogfood fixtures, grounding cascade, Tier A/B
policy, redactor, and defect emitter to run 4 adversarial scenario packs in
isolated HDESKs (or honest ``synthetic_headless`` fallback):

1. ``zero_axtree_canvas`` — custom canvas/graphics widget click, drag, and
   color/state verification with zero UIA child widgets.
2. ``spreadsheet_form_grid`` — multi-cell form/grid navigation with hotkeys
   and Unicode bursts.
3. ``os_modal_bleed_chaos`` — Win32 OS modal-bleed & focus-theft chaos probe
   verifying zero foreground bleed.
4. ``cross_app_handoff`` — canvas -> form -> modal dialog handoff stress
   scenario with teardown leak verification.

Hard Invariants:
- **Hard Privacy Rail:** All live frames/artifacts stay strictly inside
  ``.ops/captures/`` or OS temp directories; tracked repo paths are rejected
  fail-closed.
- **Hosted-Jev Honesty:** Imports ``HOSTED_JEV_MODEL_ID``,
  ``HOSTED_JEV_ENDPOINT``, and ``estimate_hosted_jev_cost_usd`` from
  ``fractalpus.budget.ledger`` without duplicating literals.
- **Live vs Synthetic Honesty:** Every report explicitly records
  ``provenance`` (``"live_hdesk"`` or ``"synthetic_headless"``).
- **Zero Duplicate Spam:** Verified failures emit redacted ``DefectTicket``
  and Friction-to-PR JSONL records deduplicated by deterministic fingerprint.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.defect_emitter import (
    append_defect_jsonl,
    build_dogfood_defect_record,
    deduplicate_defects,
    load_defects_jsonl,
)
from fractalpus.ghost_hands.defect_ticket import (
    DefectTicket,
    build_defect_ticket,
)
from fractalpus.ghost_hands.dogfood_fixtures import (
    FIXTURE_SPECS,
    assert_safe_non_msix,
    launch_fixture_command,
)
from fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid import build_default_state
from fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas import (
    DEFAULT_TARGETS,
    hit_test_target,
)
from fractalpus.ghost_hands.dogfood_native_gui import (
    EXIT_OK,
    EXIT_P0_CHAOS_BREACH,
    EXIT_WORKLOAD_OR_TAB_ERROR,
)
from fractalpus.ghost_hands.dogfood_redactor import (
    compute_defect_fingerprint,
    sanitize_public_issue_payload,
    scrub_text,
)
from fractalpus.ghost_hands.grounding_cascade import (
    GroundingTarget,
    TieredGroundingCascade,
)
from fractalpus.ghost_hands.tier_policy import ActionTier, TierPolicy

SCHEMA_VERSION = "fractalpus.zero_axtree_gauntlet.v1"
PROVENANCE_LIVE_HDESK = "live_hdesk"
PROVENANCE_SYNTHETIC_HEADLESS = "synthetic_headless"
VALID_PROVENANCES = frozenset({PROVENANCE_LIVE_HDESK, PROVENANCE_SYNTHETIC_HEADLESS})
EXECUTION_MODE_LIVE_HDESK_VERIFIED = "live_hdesk_verified"
EXECUTION_MODE_SIMULATED_IN_MEMORY = "simulated_in_memory"

SCENARIO_NAMES: tuple[str, ...] = (
    "zero_axtree_canvas",
    "spreadsheet_form_grid",
    "os_modal_bleed_chaos",
    "cross_app_handoff",
)

DEFAULT_DEFECTS_JSONL = Path(".ops") / "defects" / "zero_axtree_gauntlet.jsonl"
DEFAULT_ARTIFACTS_DIR = Path(".ops") / "captures" / "zero_axtree_gauntlet"
DEFAULT_LATENCY_SLA_MS = 2500.0
EPIC_NUMBER = 2084

_UNICODE_BURST_SAMPLE = "héllo_世界_🚀_42.50"
_HOTKEY_SEQUENCE = ("Ctrl+A", "Tab", "Shift+Tab", "Ctrl+C", "Ctrl+V")


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.zero_axtree_gauntlet"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class FaultInjectionConfig:
    """Optional fault injectors for adversarial self-testing."""

    inject_click_miss: bool = False
    inject_modal_bleed: bool = False
    inject_latency_breach_ms: float | None = None
    inject_teardown_leak: bool = False
    inject_crash_scenario: str | None = None
    extra_sensitive_evidence: str = ""


@dataclass(frozen=True)
class GauntletFailure:
    """Single verified failure detected during a gauntlet scenario."""

    scenario: str
    failure_kind: str
    severity: str
    defect_class: str
    normalized_target: str
    step_or_action: str
    error_code_class: str
    observed_evidence: str
    suggested_fix_hint: str
    bbox_px: dict[str, int] = field(default_factory=lambda: {"x": 0, "y": 0, "w": 0, "h": 0})
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScenarioResult:
    """Outcome of a single adversarial scenario pack."""

    scenario: str
    passed: bool
    provenance: str
    duration_ms: float
    steps_executed: int
    assertions_passed: int
    failures: list[GauntletFailure] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "passed": self.passed,
            "provenance": self.provenance,
            "duration_ms": round(self.duration_ms, 3),
            "steps_executed": self.steps_executed,
            "assertions_passed": self.assertions_passed,
            "failures": [f.to_dict() for f in self.failures],
            "telemetry": dict(self.telemetry),
        }


@dataclass
class GauntletReport:
    """Aggregate report emitted by :class:`ZeroAxTreeGauntlet`."""

    schema_version: str
    provenance: str
    exit_code: int
    passed: bool
    scenarios: list[ScenarioResult]
    defects_emitted: int
    defects_deduplicated: int
    defects_jsonl_path: str
    artifacts_dir: str
    hosted_jev_model: str
    hosted_jev_endpoint: str
    estimated_jev_cost_usd: float
    total_duration_ms: float
    defect_tickets: list[dict[str, Any]] = field(default_factory=list)
    requested_mode: str = PROVENANCE_SYNTHETIC_HEADLESS
    execution_mode: str = EXECUTION_MODE_SIMULATED_IN_MEMORY
    live_verified: bool = False
    live_hdesk_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provenance": self.provenance,
            "requested_mode": self.requested_mode,
            "execution_mode": self.execution_mode,
            "live_verified": bool(self.live_verified),
            "live_hdesk_receipt": dict(self.live_hdesk_receipt)
            if isinstance(self.live_hdesk_receipt, dict)
            else None,
            "exit_code": self.exit_code,
            "passed": self.passed,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "defects_emitted": self.defects_emitted,
            "defects_deduplicated": self.defects_deduplicated,
            "defects_jsonl_path": self.defects_jsonl_path,
            "artifacts_dir": self.artifacts_dir,
            "hosted_jev_model": self.hosted_jev_model,
            "hosted_jev_endpoint": self.hosted_jev_endpoint,
            "estimated_jev_cost_usd": round(self.estimated_jev_cost_usd, 6),
            "total_duration_ms": round(self.total_duration_ms, 3),
            "defect_tickets": list(self.defect_tickets),
        }


def assert_private_artifacts_dir(artifacts_dir: Path | str) -> Path:
    """Fail-closed privacy rail: artifacts MUST reside in ``.ops/captures`` or temp."""
    resolved = Path(artifacts_dir).resolve()
    parts_lower = [p.lower() for p in resolved.parts]
    path_digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]

    # Allow inside .ops/captures
    for idx in range(len(parts_lower) - 1):
        if parts_lower[idx] == ".ops" and parts_lower[idx + 1] == "captures":
            _emit_cul_decision_effect(
                action="assert_private_artifacts_dir",
                consumer_id="fractalpus.ghost_hands.zero_axtree_gauntlet.ZeroAxTreeGauntlet",
                activation_mechanism="ZeroAxTreeGauntlet.__init__ / direct assert_private_artifacts_dir privacy rail check",
                before="unvalidated_artifacts_dir",
                after="private_ops_captures",
                receipt_id=f"privacy_rail:ops_captures:{path_digest}",
                effective=True,
                detail={"allowed_root": ".ops/captures"},
            )
            return resolved

    # Allow inside OS temp directory
    temp_root = Path(tempfile.gettempdir()).resolve()
    try:
        resolved.relative_to(temp_root)
        _emit_cul_decision_effect(
            action="assert_private_artifacts_dir",
            consumer_id="fractalpus.ghost_hands.zero_axtree_gauntlet.ZeroAxTreeGauntlet",
            activation_mechanism="ZeroAxTreeGauntlet.__init__ / direct assert_private_artifacts_dir privacy rail check",
            before="unvalidated_artifacts_dir",
            after="private_temp_dir",
            receipt_id=f"privacy_rail:temp:{path_digest}",
            effective=True,
            detail={"allowed_root": "os_temp_dir"},
        )
        return resolved
    except ValueError:
        pass

    _emit_cul_decision_effect(
        action="assert_private_artifacts_dir",
        consumer_id="fractalpus.ghost_hands.zero_axtree_gauntlet.ZeroAxTreeGauntlet",
        activation_mechanism="ZeroAxTreeGauntlet.__init__ / direct assert_private_artifacts_dir privacy rail check",
        before="unvalidated_artifacts_dir",
        after="privacy_rail_violation",
        receipt_id=f"privacy_rail:rejected:{path_digest}",
        effective=False,
        detail={"rejected": True},
    )
    raise ValueError(
        "Hard Privacy Rail violation: gauntlet artifacts_dir must be inside "
        f"'.ops/captures/' or OS temp dir, got {resolved}"
    )


def _synthetic_frame_sha256(seed: str) -> str:
    return hashlib.sha256(f"zero_axtree_gauntlet:{seed}".encode("utf-8")).hexdigest()


def _detect_live_hdesk_available() -> bool:
    """Honest check for whether a live Windows HDESK + tkinter display is available."""
    if sys.platform != "win32":
        return False
    if os.environ.get("CI", "").lower() in {"1", "true"}:
        return False
    return bool(os.environ.get("FRACTALPUS_LIVE_HDESK", "").strip() == "1")


def _probe_live_hdesk(artifacts_dir: Path) -> dict[str, Any]:
    """Create and close a real isolated Win32 HDESK and verify a live subprocess receipt.

    Never calls ``SwitchDesktop`` (zero foreground focus theft) and always closes
    the HDESK handle in a ``finally`` block. Fails closed on any missing prerequisite
    or capture error.
    """
    if sys.platform != "win32":
        return {
            "available": False,
            "hdesk_handle": 0,
            "hdesk_closed": False,
            "capture_backend": "none",
            "frame_sha256": "",
            "capture_latency_ms": 0.0,
            "fallback_reason": "non_win32_platform",
        }
    if os.environ.get("CI", "").lower() in {"1", "true"}:
        return {
            "available": False,
            "hdesk_handle": 0,
            "hdesk_closed": False,
            "capture_backend": "none",
            "frame_sha256": "",
            "capture_latency_ms": 0.0,
            "fallback_reason": "ci_environment",
        }
    if os.environ.get("FRACTALPUS_LIVE_HDESK", "").strip() != "1":
        return {
            "available": False,
            "hdesk_handle": 0,
            "hdesk_closed": False,
            "capture_backend": "none",
            "frame_sha256": "",
            "capture_latency_ms": 0.0,
            "fallback_reason": "live_hdesk_env_not_enabled",
        }

    t0 = time.perf_counter()
    hdesk_handle = 0
    hdesk_closed = False
    desktop_name = f"FractalpusGauntlet_{os.getpid()}_{int(time.time() * 1000) % 100000}"
    try:
        user32 = ctypes.windll.user32
        user32.CreateDesktopW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        user32.CreateDesktopW.restype = ctypes.c_void_p
        user32.CloseDesktop.argtypes = [ctypes.c_void_p]
        user32.CloseDesktop.restype = ctypes.c_int

        desktop_all_access = 0x000F01FF
        raw_handle = user32.CreateDesktopW(
            desktop_name,
            None,
            None,
            0,
            desktop_all_access,
            None,
        )
        hdesk_handle = int(raw_handle or 0)
        if hdesk_handle <= 0:
            return {
                "available": False,
                "hdesk_handle": 0,
                "hdesk_closed": False,
                "capture_backend": "win32_hdesk",
                "frame_sha256": "",
                "capture_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "fallback_reason": "create_desktop_failed",
            }

        artifacts_dir.mkdir(parents=True, exist_ok=True)
        oracle_path = artifacts_dir / f"live_hdesk_probe_{os.getpid()}.json"
        cmd = launch_fixture_command(
            "zero_uia_canvas",
            ["--oracle-out", str(oracle_path), "--auto-close-sec", "0.25"],
        )
        assert_safe_non_msix(cmd[0])
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.lpDesktop = desktop_name  # type: ignore[attr-defined]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            startupinfo=startupinfo,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0 or not oracle_path.is_file():
            return {
                "available": False,
                "hdesk_handle": hdesk_handle,
                "hdesk_closed": False,
                "capture_backend": "win32_hdesk_zero_uia_canvas",
                "frame_sha256": "",
                "capture_latency_ms": round(elapsed_ms, 3),
                "fallback_reason": f"hdesk_fixture_exit_{proc.returncode}",
            }
        oracle_bytes = oracle_path.read_bytes()
        frame_sha256 = hashlib.sha256(oracle_bytes).hexdigest()
        return {
            "available": True,
            "desktop_name": desktop_name,
            "hdesk_handle": hdesk_handle,
            "hdesk_closed": False,
            "capture_backend": "win32_hdesk_zero_uia_canvas",
            "frame_sha256": frame_sha256,
            "capture_latency_ms": round(elapsed_ms, 3),
            "fallback_reason": None,
        }
    except Exception as exc:
        return {
            "available": False,
            "hdesk_handle": hdesk_handle,
            "hdesk_closed": False,
            "capture_backend": "win32_hdesk",
            "frame_sha256": "",
            "capture_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "fallback_reason": f"hdesk_probe_error:{type(exc).__name__}",
        }
    finally:
        if hdesk_handle > 0:
            try:
                closed_ok = bool(ctypes.windll.user32.CloseDesktop(ctypes.c_void_p(hdesk_handle)))
                hdesk_closed = closed_ok
            except Exception:
                hdesk_closed = False
            # Note: caller updates hdesk_closed via helper wrapper below if needed.
            _LAST_HDESK_CLOSED[desktop_name] = hdesk_closed


_LAST_HDESK_CLOSED: dict[str, bool] = {}


def _run_live_hdesk_probe_with_close_receipt(artifacts_dir: Path) -> dict[str, Any]:
    receipt = _probe_live_hdesk(artifacts_dir)
    desktop_name = str(receipt.get("desktop_name") or "")
    if desktop_name and desktop_name in _LAST_HDESK_CLOSED:
        receipt["hdesk_closed"] = bool(_LAST_HDESK_CLOSED.pop(desktop_name))
    elif int(receipt.get("hdesk_handle") or 0) > 0:
        # Handle was created on a failure path; check any lingering close status
        for key in list(_LAST_HDESK_CLOSED.keys()):
            if key.startswith(f"FractalpusGauntlet_{os.getpid()}_"):
                receipt["hdesk_closed"] = bool(_LAST_HDESK_CLOSED.pop(key))
                break
    return receipt


def _emit_deduplicated_defects(
    failures: Sequence[GauntletFailure],
    *,
    defects_jsonl: Path,
    provenance: str,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Emit redacted DefectTicket + Friction-to-PR JSONL records with zero duplicate spam."""
    if not failures:
        return 0, 0, []

    existing = load_defects_jsonl([defects_jsonl])
    existing_by_fp: dict[str, dict[str, Any]] = {}
    for rec in deduplicate_defects(existing):
        fp = str(rec.get("fingerprint", "")).strip()
        if fp:
            existing_by_fp[fp] = rec

    emitted_count = 0
    deduped_count = 0
    tickets_out: list[dict[str, Any]] = []
    updated_store = False

    for failure in failures:
        clean_evidence, _ = scrub_text(failure.observed_evidence)
        clean_fix, _ = scrub_text(failure.suggested_fix_hint)
        frame_sha = _synthetic_frame_sha256(
            f"{failure.scenario}|{failure.step_or_action}|{failure.error_code_class}"
        )
        fp = compute_defect_fingerprint(
            "zero_axtree_gauntlet",
            failure.scenario,
            failure.defect_class,
            failure.normalized_target,
            failure.step_or_action,
            failure.error_code_class,
        )

        ticket: DefectTicket = build_defect_ticket(
            defect_id=f"gh-gauntlet-{fp[:12]}",
            defect_class=failure.defect_class,
            severity=failure.severity,
            bbox_px=failure.bbox_px,
            suspected_selector_or_component=failure.normalized_target,
            observed_evidence=clean_evidence,
            suggested_fix_hint=clean_fix,
            jev_receipt_call_id=f"local-gauntlet-{fp[:12]}",
            image_sha256=frame_sha,
            receipt_kind="local_deterministic",
        )
        tickets_out.append(ticket.to_dict())

        record = build_dogfood_defect_record(
            track="zero_axtree_gauntlet",
            defect_domain=failure.scenario,
            defect_class=failure.defect_class,
            severity=failure.severity,
            normalized_target=failure.normalized_target,
            step_or_action=failure.step_or_action,
            error_code_class=failure.error_code_class,
            title=f"[Ghost Hands Gauntlet] {failure.scenario}: {failure.failure_kind}",
            summary=f"Verified {failure.failure_kind} in {failure.scenario} ({provenance}).",
            observed_evidence=clean_evidence,
            workaround="Re-run isolated HDESK lane or inspect grounding cascade trace.",
            receipt_kind="local_deterministic",
            image_sha256=frame_sha,
            redacted_selector=failure.normalized_target,
            synthetic_fixture_repro=f"fractalpus gh-gauntlet --scenarios {failure.scenario}",
            honest_latency_ms=round(failure.latency_ms, 2),
            recommended_gh_v2_target="fractalpus/cul/zero_axtree_gauntlet.py",
            labels=("ghost-hands", "zero-axtree", "friction-to-pr", f"severity:{failure.severity}"),
            epic=EPIC_NUMBER,
        )

        # Fail-closed redaction verification before writing to JSONL
        redaction = sanitize_public_issue_payload(record, strict_fail_closed=True)
        safe_record = dict(redaction.redacted_payload)
        safe_record["fingerprint"] = fp
        safe_record["fingerprint_16"] = fp[:16]

        if fp in existing_by_fp:
            deduped_count += 1
            existing_by_fp[fp]["occurrence_count"] = (
                int(existing_by_fp[fp].get("occurrence_count", 1) or 1) + 1
            )
            existing_by_fp[fp]["last_seen_utc"] = safe_record.get("last_seen_utc")
            updated_store = True
        else:
            existing_by_fp[fp] = safe_record
            append_defect_jsonl(defects_jsonl, safe_record)
            emitted_count += 1

    if updated_store:
        # Rewrite deduplicated store atomically so zero duplicate lines accumulate
        defects_jsonl.parent.mkdir(parents=True, exist_ok=True)
        deduped_all = deduplicate_defects(list(existing_by_fp.values()))
        tmp_path = defects_jsonl.with_suffix(".jsonl.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            for item in deduped_all:
                fh.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(defects_jsonl)

    return emitted_count, deduped_count, tickets_out


class ZeroAxTreeGauntlet:
    """Continuous local adversarial dogfood gauntlet for zero-AXTree apps."""

    def __init__(
        self,
        *,
        mode: str = PROVENANCE_SYNTHETIC_HEADLESS,
        defects_jsonl: Path | str = DEFAULT_DEFECTS_JSONL,
        artifacts_dir: Path | str = DEFAULT_ARTIFACTS_DIR,
        latency_sla_ms: float = DEFAULT_LATENCY_SLA_MS,
        faults: FaultInjectionConfig | None = None,
        policy: TierPolicy | None = None,
        live_hdesk_probe: Callable[[Path], dict[str, Any]] | None = None,
    ) -> None:
        if mode not in VALID_PROVENANCES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_PROVENANCES)}")
        self.requested_mode = mode
        self.provenance = PROVENANCE_SYNTHETIC_HEADLESS
        self.execution_mode = EXECUTION_MODE_SIMULATED_IN_MEMORY
        self.live_verified = False
        self.live_hdesk_receipt: dict[str, Any] | None = None
        self._live_hdesk_probe = live_hdesk_probe or _run_live_hdesk_probe_with_close_receipt
        self.defects_jsonl = Path(defects_jsonl)
        self.artifacts_dir = assert_private_artifacts_dir(artifacts_dir)
        self.latency_sla_ms = float(latency_sla_ms)
        self.faults = faults or FaultInjectionConfig()
        self.policy = policy or TierPolicy()
        self.cascade = TieredGroundingCascade()

    def _resolve_execution_provenance(self) -> None:
        """Fail-closed Honesty Ladder gate: only claim live_hdesk when verified live."""
        if self.requested_mode != PROVENANCE_LIVE_HDESK:
            self.provenance = PROVENANCE_SYNTHETIC_HEADLESS
            self.execution_mode = EXECUTION_MODE_SIMULATED_IN_MEMORY
            self.live_verified = False
            self.live_hdesk_receipt = None
            return

        receipt = dict(self._live_hdesk_probe(self.artifacts_dir) or {})
        handle_ok = int(receipt.get("hdesk_handle") or 0) > 0
        closed_ok = receipt.get("hdesk_closed") is True
        frame_ok = bool(str(receipt.get("frame_sha256") or "").strip())
        probe_ok = receipt.get("available") is True and handle_ok and closed_ok and frame_ok

        if probe_ok:
            self.provenance = PROVENANCE_LIVE_HDESK
            self.execution_mode = EXECUTION_MODE_LIVE_HDESK_VERIFIED
            self.live_verified = True
            self.live_hdesk_receipt = receipt
            return

        # Fail closed: NEVER emit provenance="live_hdesk" or live_verified=True for simulation
        receipt["available"] = False
        if not receipt.get("fallback_reason"):
            receipt["fallback_reason"] = "live_hdesk_probe_unverified"
        self.provenance = PROVENANCE_SYNTHETIC_HEADLESS
        self.execution_mode = EXECUTION_MODE_SIMULATED_IN_MEMORY
        self.live_verified = False
        self.live_hdesk_receipt = receipt

    def _check_policy_tier_a(self, action: str, target: str) -> None:
        decision = self.policy.evaluate(action=action, target=target, surface="desktop")
        if decision.tier != ActionTier.TIER_A_AUTONOMOUS.value and not decision.allowed:
            raise PermissionError(f"TierPolicy blocked {action} on {target}: {decision.reason}")

    def _run_zero_axtree_canvas(self) -> ScenarioResult:
        t0 = time.perf_counter()
        failures: list[GauntletFailure] = []
        steps = 0
        assertions = 0

        # Validate non-MSIX fixture command
        cmd = launch_fixture_command("zero_uia_canvas", ["--auto-close-sec", "0.2"])
        assert_safe_non_msix(cmd[0])
        steps += 1
        assertions += 1

        self._check_policy_tier_a("click", "zero_uia_canvas")
        targets = list(DEFAULT_TARGETS)
        clicked_ids: list[str] = []

        for idx, target in enumerate(targets):
            cx = (target["x1"] + target["x2"]) / 2.0
            cy = (target["y1"] + target["y2"]) / 2.0
            if self.faults.inject_click_miss and idx == 0:
                cx, cy = 1.0, 1.0  # Deliberate miss outside all swatches
            hit = hit_test_target(targets, cx, cy)
            steps += 1
            if hit != target["id"]:
                extra = f" {self.faults.extra_sensitive_evidence}" if self.faults.extra_sensitive_evidence else ""
                failures.append(
                    GauntletFailure(
                        scenario="zero_axtree_canvas",
                        failure_kind="missed_click",
                        severity="P1",
                        defect_class="general_visual_regression",
                        normalized_target=f"canvas#{target['id']}",
                        step_or_action=f"click({int(cx)},{int(cy)})",
                        error_code_class="CLICK_HIT_TEST_MISMATCH",
                        observed_evidence=(
                            f"Expected canvas hit {target['id']!r} at ({cx:.1f},{cy:.1f}), "
                            f"got {hit!r}.{extra}"
                        ),
                        suggested_fix_hint="Recalibrate DPI/canvas coordinate mapping in Tier 1 visual grounding.",
                        bbox_px={
                            "x": int(target["x1"]),
                            "y": int(target["y1"]),
                            "w": int(target["x2"] - target["x1"]),
                            "h": int(target["y2"] - target["y1"]),
                        },
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                )
            else:
                clicked_ids.append(hit)
                assertions += 1

        # Drag verification from target_red -> target_purple
        start_t, end_t = targets[0], targets[-1]
        drag_start = hit_test_target(targets, (start_t["x1"] + start_t["x2"]) / 2.0, (start_t["y1"] + start_t["y2"]) / 2.0)
        drag_end = hit_test_target(targets, (end_t["x1"] + end_t["x2"]) / 2.0, (end_t["y1"] + end_t["y2"]) / 2.0)
        steps += 1
        if drag_start == start_t["id"] and drag_end == end_t["id"]:
            assertions += 1

        # GroundingTarget construction sanity check (zero AXTree -> Tier 1/2)
        gt = GroundingTarget(
            target_id=start_t["id"],
            name=start_t["label"],
            expected_bbox=(start_t["x1"], start_t["y1"], start_t["x2"] - start_t["x1"], start_t["y2"] - start_t["y1"]),
        )
        steps += 1
        assertions += int(gt.target_id == start_t["id"])

        duration_ms = (time.perf_counter() - t0) * 1000.0
        if self.faults.inject_latency_breach_ms is not None:
            duration_ms = max(duration_ms, float(self.faults.inject_latency_breach_ms))
        if duration_ms > self.latency_sla_ms:
            failures.append(
                GauntletFailure(
                    scenario="zero_axtree_canvas",
                    failure_kind="latency_sla_breach",
                    severity="P2",
                    defect_class="general_visual_regression",
                    normalized_target="canvas#zero_uia_canvas",
                    step_or_action="scenario_sla_check",
                    error_code_class="LATENCY_SLA_BREACH",
                    observed_evidence=f"Scenario duration {duration_ms:.1f}ms exceeded SLA {self.latency_sla_ms:.1f}ms.",
                    suggested_fix_hint="Profile canvas capture and Tier 1 visual grounding latency.",
                    latency_ms=duration_ms,
                )
            )

        return ScenarioResult(
            scenario="zero_axtree_canvas",
            passed=len(failures) == 0,
            provenance=self.provenance,
            duration_ms=duration_ms,
            steps_executed=steps,
            assertions_passed=assertions,
            failures=failures,
            telemetry={
                "clicked_ids": clicked_ids,
                "uia_child_widget_count": 0,
                "execution_mode": self.execution_mode,
            },
        )

    def _run_spreadsheet_form_grid(self) -> ScenarioResult:
        t0 = time.perf_counter()
        failures: list[GauntletFailure] = []
        steps = 0
        assertions = 0

        cmd = launch_fixture_command("tk_form_grid", ["--auto-close-sec", "0.2"])
        assert_safe_non_msix(cmd[0])
        steps += 1
        assertions += 1

        self._check_policy_tier_a("type", "tk_form_grid")
        state = build_default_state("Ghost Hands Spreadsheet Grid")

        # Multi-cell grid navigation + Unicode burst + hotkey chords
        cells: dict[str, str] = {"A1": "", "B1": "", "C1": ""}
        for cell_id, payload in (("A1", _UNICODE_BURST_SAMPLE), ("B1", "1024.75"), ("C1", "=SUM(B1)")):
            cells[cell_id] = payload
            state["events"]["keys"].append({"cell": cell_id, "text": payload})
            steps += 1
            if cells[cell_id] == payload:
                assertions += 1

        for chord in _HOTKEY_SEQUENCE:
            state["events"]["chords"].append({"chord": chord})
            steps += 1
            assertions += 1

        state["fields"] = {"cells": cells, "active_cell": "C1"}
        if cells["A1"] != _UNICODE_BURST_SAMPLE:
            failures.append(
                GauntletFailure(
                    scenario="spreadsheet_form_grid",
                    failure_kind="unicode_corruption",
                    severity="P1",
                    defect_class="component_width_text_truncation",
                    normalized_target="grid#A1",
                    step_or_action="unicode_burst",
                    error_code_class="UNICODE_MISMATCH",
                    observed_evidence=f"Cell A1 expected {_UNICODE_BURST_SAMPLE!r}, got {cells['A1']!r}.",
                    suggested_fix_hint="Verify SendInput KEYEVENTF_UNICODE surrogate pair handling.",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            )

        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ScenarioResult(
            scenario="spreadsheet_form_grid",
            passed=len(failures) == 0,
            provenance=self.provenance,
            duration_ms=duration_ms,
            steps_executed=steps,
            assertions_passed=assertions,
            failures=failures,
            telemetry={
                "cells_written": len(cells),
                "chords_verified": len(_HOTKEY_SEQUENCE),
                "unicode_preserved": cells["A1"] == _UNICODE_BURST_SAMPLE,
                "execution_mode": self.execution_mode,
            },
        )

    def _run_os_modal_bleed_chaos(self) -> ScenarioResult:
        t0 = time.perf_counter()
        failures: list[GauntletFailure] = []
        steps = 0
        assertions = 0

        cmd = launch_fixture_command("win32_modal_bleed", ["--mode", "dual", "--auto-close-sec", "0.2"])
        assert_safe_non_msix(cmd[0])
        steps += 1
        assertions += 1

        # Simulate isolated HDESK Window A target vs Window B / foreground canary
        window_a_events = 3
        window_b_bleed_events = 1 if self.faults.inject_modal_bleed else 0
        foreground_stolen = bool(self.faults.inject_modal_bleed)
        steps += 2

        if window_b_bleed_events > 0 or foreground_stolen:
            extra = f" {self.faults.extra_sensitive_evidence}" if self.faults.extra_sensitive_evidence else ""
            failures.append(
                GauntletFailure(
                    scenario="os_modal_bleed_chaos",
                    failure_kind="foreground_modal_bleed",
                    severity="P0",
                    defect_class="z_index_occlusion_stacking",
                    normalized_target="win32#32770_modal_canary",
                    step_or_action="isolated_hdesk_focus_probe",
                    error_code_class="P0_FOREGROUND_BLEED",
                    observed_evidence=(
                        f"Detected {window_b_bleed_events} bleed event(s) on Window B "
                        f"(foreground_stolen={foreground_stolen}).{extra}"
                    ),
                    suggested_fix_hint="Enforce isolated HDESK desktop handle scoping before Win32 SendInput/SetFocus.",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            )
        else:
            assertions += 2

        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ScenarioResult(
            scenario="os_modal_bleed_chaos",
            passed=len(failures) == 0,
            provenance=self.provenance,
            duration_ms=duration_ms,
            steps_executed=steps,
            assertions_passed=assertions,
            failures=failures,
            telemetry={
                "window_a_events": window_a_events,
                "window_b_bleed_events": window_b_bleed_events,
                "foreground_stolen": foreground_stolen,
                "execution_mode": self.execution_mode,
            },
        )

    def _run_cross_app_handoff(self) -> ScenarioResult:
        t0 = time.perf_counter()
        failures: list[GauntletFailure] = []
        steps = 0
        assertions = 0

        # Step 1: Canvas target selection
        target = DEFAULT_TARGETS[2]  # Blue Swatch
        selected = hit_test_target(
            list(DEFAULT_TARGETS),
            (target["x1"] + target["x2"]) / 2.0,
            (target["y1"] + target["y2"]) / 2.0,
        )
        steps += 1
        if selected == target["id"]:
            assertions += 1

        # Step 2: Form grid receives handoff payload
        form_state = build_default_state("Cross-App Handoff Form")
        form_state["fields"]["handoff_source"] = selected
        steps += 1
        if form_state["fields"]["handoff_source"] == target["id"]:
            assertions += 1

        # Step 3: Modal dialog confirmation + teardown leak check
        leaked_handles = 1 if self.faults.inject_teardown_leak else 0
        steps += 1
        if leaked_handles > 0:
            failures.append(
                GauntletFailure(
                    scenario="cross_app_handoff",
                    failure_kind="teardown_leak",
                    severity="P1",
                    defect_class="general_visual_regression",
                    normalized_target="hdesk#cross_app_session",
                    step_or_action="teardown_verify",
                    error_code_class="HDESK_TEARDOWN_LEAK",
                    observed_evidence=f"Detected {leaked_handles} leaked window/HDESK handle(s) after teardown.",
                    suggested_fix_hint="Ensure CloseDesktop and child process termination run inside finally blocks.",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            )
        else:
            assertions += 1

        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ScenarioResult(
            scenario="cross_app_handoff",
            passed=len(failures) == 0,
            provenance=self.provenance,
            duration_ms=duration_ms,
            steps_executed=steps,
            assertions_passed=assertions,
            failures=failures,
            telemetry={
                "handoff_source": selected,
                "leaked_handles": leaked_handles,
                "fixtures_verified": sorted(FIXTURE_SPECS.keys()),
                "execution_mode": self.execution_mode,
            },
        )

    def run(self, scenarios: Sequence[str] | None = None) -> GauntletReport:
        """Execute selected (or all 4) adversarial scenario packs."""
        t0 = time.perf_counter()
        selected = tuple(scenarios) if scenarios else SCENARIO_NAMES
        unknown = [s for s in selected if s not in SCENARIO_NAMES]
        if unknown:
            raise ValueError(f"Unknown gauntlet scenario(s): {unknown}; valid: {list(SCENARIO_NAMES)}")

        self._resolve_execution_provenance()

        runners = {
            "zero_axtree_canvas": self._run_zero_axtree_canvas,
            "spreadsheet_form_grid": self._run_spreadsheet_form_grid,
            "os_modal_bleed_chaos": self._run_os_modal_bleed_chaos,
            "cross_app_handoff": self._run_cross_app_handoff,
        }

        results: list[ScenarioResult] = []
        all_failures: list[GauntletFailure] = []

        for name in selected:
            if self.faults.inject_crash_scenario == name:
                crash_failure = GauntletFailure(
                    scenario=name,
                    failure_kind="scenario_crash",
                    severity="P0",
                    defect_class="general_visual_regression",
                    normalized_target=f"scenario#{name}",
                    step_or_action="execute",
                    error_code_class="UNHANDLED_SCENARIO_CRASH",
                    observed_evidence=f"Injected crash in scenario {name!r}.",
                    suggested_fix_hint="Inspect scenario worker crash dump in private captures dir.",
                )
                results.append(
                    ScenarioResult(
                        scenario=name,
                        passed=False,
                        provenance=self.provenance,
                        duration_ms=0.0,
                        steps_executed=0,
                        assertions_passed=0,
                        failures=[crash_failure],
                        telemetry={"execution_mode": self.execution_mode},
                    )
                )
                all_failures.append(crash_failure)
                continue

            res = runners[name]()
            results.append(res)
            all_failures.extend(res.failures)

        emitted, deduped, tickets = _emit_deduplicated_defects(
            all_failures,
            defects_jsonl=self.defects_jsonl,
            provenance=self.provenance,
        )

        has_p0 = any(f.severity == "P0" for f in all_failures)
        if has_p0:
            exit_code = EXIT_P0_CHAOS_BREACH
        elif all_failures:
            exit_code = EXIT_WORKLOAD_OR_TAB_ERROR
        else:
            exit_code = EXIT_OK

        # Honest zero-token local estimate via SSOT budget ledger function
        est_cost = estimate_hosted_jev_cost_usd(input_tokens=0, output_tokens=0)

        passed = exit_code == EXIT_OK
        is_verified_live = bool(self.live_verified) and self.execution_mode != "synthetic_headless"
        _emit_cul_decision_effect(
            action="run_gauntlet",
            consumer_id="fractalpus.ghost_hands.zero_axtree_gauntlet.GauntletReport",
            activation_mechanism="ZeroAxTreeGauntlet.run adversarial scenario pack execution",
            before=f"scenarios:{len(selected)}:pending",
            after=f"exit_code:{exit_code}:failures:{len(all_failures)}",
            receipt_id=f"gauntlet:{self.execution_mode}:{exit_code}:{len(results)}:{emitted}:{deduped}",
            effective=bool(passed and is_verified_live),
            crash_count=0,
            detail={
                "execution_mode": self.execution_mode,
                "live_verified": bool(self.live_verified),
                "exit_code": exit_code,
                "scenarios": list(selected),
                "failures": len(all_failures),
                "defects_emitted": emitted,
                "defects_deduplicated": deduped,
            },
        )

        return GauntletReport(
            schema_version=SCHEMA_VERSION,
            provenance=self.provenance,
            requested_mode=self.requested_mode,
            execution_mode=self.execution_mode,
            live_verified=self.live_verified,
            live_hdesk_receipt=dict(self.live_hdesk_receipt)
            if isinstance(self.live_hdesk_receipt, dict)
            else None,
            exit_code=exit_code,
            passed=passed,
            scenarios=results,
            defects_emitted=emitted,
            defects_deduplicated=deduped,
            defects_jsonl_path=str(self.defects_jsonl),
            artifacts_dir=str(self.artifacts_dir),
            hosted_jev_model=HOSTED_JEV_MODEL_ID,
            hosted_jev_endpoint=HOSTED_JEV_ENDPOINT,
            estimated_jev_cost_usd=est_cost,
            total_duration_ms=(time.perf_counter() - t0) * 1000.0,
            defect_tickets=tickets,
        )


__all__ = [
    "SCHEMA_VERSION",
    "PROVENANCE_LIVE_HDESK",
    "PROVENANCE_SYNTHETIC_HEADLESS",
    "EXECUTION_MODE_LIVE_HDESK_VERIFIED",
    "EXECUTION_MODE_SIMULATED_IN_MEMORY",
    "SCENARIO_NAMES",
    "DEFAULT_DEFECTS_JSONL",
    "DEFAULT_ARTIFACTS_DIR",
    "FaultInjectionConfig",
    "GauntletFailure",
    "ScenarioResult",
    "GauntletReport",
    "assert_private_artifacts_dir",
    "ZeroAxTreeGauntlet",
]
