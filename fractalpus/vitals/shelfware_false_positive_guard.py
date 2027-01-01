"""False-positive guard for degraded-organ and shelfware reachability alerts.

Cross-checks reported degraded-organ alerts against live import and callable
probe evidence. Only organs with valid, error-free live probe corroboration
are cleared as ``false_positive_cleared``; any import error, missing callable,
probe exception, or uncorroborated/missing evidence remains
``confirmed_degraded`` fail-closed with exact diagnostics.

Pure Python 3.10+ stdlib. Zero hardcoded host paths. Zero invented caps.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

CLASSIFICATION_FALSE_POSITIVE_CLEARED = "false_positive_cleared"
CLASSIFICATION_CONFIRMED_DEGRADED = "confirmed_degraded"


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in compact ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class OrganProbeEvidence:
    """Live import/callable verification evidence for a single organ."""

    organ_id: str
    module_path: str
    callable_name: str | None = None
    import_ok: bool = False
    callable_ok: bool = False
    probe_error: str | None = None
    reported_degraded: bool = True
    reported_reason: str = ""
    probed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe evidence to a JSON-friendly dictionary."""
        return {
            "organ_id": self.organ_id,
            "module_path": self.module_path,
            "callable_name": self.callable_name,
            "import_ok": self.import_ok,
            "callable_ok": self.callable_ok,
            "probe_error": self.probe_error,
            "reported_degraded": self.reported_degraded,
            "reported_reason": self.reported_reason,
            "probed_at": self.probed_at,
        }


@dataclass(frozen=True)
class OrganFalsePositiveDecision:
    """Per-organ classification decision emitted by the false-positive guard."""

    organ_id: str
    module_path: str
    callable_name: str | None
    classification: str
    import_ok: bool
    callable_ok: bool
    reported_degraded: bool
    reported_reason: str
    diagnostic: str
    probe_error: str | None = None
    probed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this decision to a JSON-friendly dictionary."""
        return {
            "organ_id": self.organ_id,
            "module_path": self.module_path,
            "callable_name": self.callable_name,
            "classification": self.classification,
            "import_ok": self.import_ok,
            "callable_ok": self.callable_ok,
            "reported_degraded": self.reported_degraded,
            "reported_reason": self.reported_reason,
            "diagnostic": self.diagnostic,
            "probe_error": self.probe_error,
            "probed_at": self.probed_at,
        }


@dataclass(frozen=True)
class FalsePositiveGuardReport:
    """Aggregate report separating cleared false positives from real degradations."""

    false_positive_cleared: list[str] = field(default_factory=list)
    confirmed_degraded: list[str] = field(default_factory=list)
    decisions: list[OrganFalsePositiveDecision] = field(default_factory=list)
    all_clear: bool = True
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a JSON-friendly dictionary."""
        return {
            "false_positive_cleared": list(self.false_positive_cleared),
            "confirmed_degraded": list(self.confirmed_degraded),
            "decisions": [decision.to_dict() for decision in self.decisions],
            "all_clear": self.all_clear,
            "created_at": self.created_at,
        }


def probe_organ_live(
    organ_id: str,
    module_path: str,
    *,
    callable_name: str | None = None,
    reported_degraded: bool = True,
    reported_reason: str = "",
) -> OrganProbeEvidence:
    """Probe ``module_path`` (and optional ``callable_name``) live via ``import_module``."""
    probed_at = _utc_now_iso()
    cleaned_module = module_path.strip() if isinstance(module_path, str) else ""
    cleaned_callable = (
        callable_name.strip()
        if isinstance(callable_name, str) and callable_name.strip()
        else None
    )

    if not cleaned_module:
        return OrganProbeEvidence(
            organ_id=organ_id,
            module_path=cleaned_module,
            callable_name=cleaned_callable,
            import_ok=False,
            callable_ok=False,
            probe_error="ValueError: module_path is empty",
            reported_degraded=reported_degraded,
            reported_reason=reported_reason,
            probed_at=probed_at,
        )

    try:
        module = importlib.import_module(cleaned_module)
    except Exception as exc:  # noqa: BLE001 — fail-closed on any import-time error
        return OrganProbeEvidence(
            organ_id=organ_id,
            module_path=cleaned_module,
            callable_name=cleaned_callable,
            import_ok=False,
            callable_ok=False,
            probe_error=f"{type(exc).__name__}: {exc}",
            reported_degraded=reported_degraded,
            reported_reason=reported_reason,
            probed_at=probed_at,
        )

    if cleaned_callable is None:
        return OrganProbeEvidence(
            organ_id=organ_id,
            module_path=cleaned_module,
            callable_name=None,
            import_ok=True,
            callable_ok=True,
            probe_error=None,
            reported_degraded=reported_degraded,
            reported_reason=reported_reason,
            probed_at=probed_at,
        )

    if not hasattr(module, cleaned_callable):
        return OrganProbeEvidence(
            organ_id=organ_id,
            module_path=cleaned_module,
            callable_name=cleaned_callable,
            import_ok=True,
            callable_ok=False,
            probe_error=(
                f"AttributeError: module '{cleaned_module}' has no attribute "
                f"'{cleaned_callable}'"
            ),
            reported_degraded=reported_degraded,
            reported_reason=reported_reason,
            probed_at=probed_at,
        )

    target = getattr(module, cleaned_callable)
    if not callable(target):
        return OrganProbeEvidence(
            organ_id=organ_id,
            module_path=cleaned_module,
            callable_name=cleaned_callable,
            import_ok=True,
            callable_ok=False,
            probe_error=(
                f"TypeError: '{cleaned_module}.{cleaned_callable}' is not callable"
            ),
            reported_degraded=reported_degraded,
            reported_reason=reported_reason,
            probed_at=probed_at,
        )

    return OrganProbeEvidence(
        organ_id=organ_id,
        module_path=cleaned_module,
        callable_name=cleaned_callable,
        import_ok=True,
        callable_ok=True,
        probe_error=None,
        reported_degraded=reported_degraded,
        reported_reason=reported_reason,
        probed_at=probed_at,
    )


def _normalize_probe_map(
    probe_evidence: (
        Mapping[str, OrganProbeEvidence] | Sequence[OrganProbeEvidence] | None
    ),
) -> dict[str, OrganProbeEvidence]:
    if probe_evidence is None:
        return {}
    if isinstance(probe_evidence, Mapping):
        result: dict[str, OrganProbeEvidence] = {}
        for key, value in probe_evidence.items():
            if isinstance(value, OrganProbeEvidence):
                result[str(key)] = value
                result.setdefault(value.organ_id, value)
        return result
    return {
        ev.organ_id: ev for ev in probe_evidence if isinstance(ev, OrganProbeEvidence)
    }


def _normalize_alert(raw_alert: Mapping[str, Any] | str) -> dict[str, Any]:
    if isinstance(raw_alert, str):
        return {
            "organ_id": raw_alert,
            "module_path": "",
            "callable_name": None,
            "reported_degraded": True,
            "reported_reason": "",
        }
    organ_id = str(
        raw_alert.get("organ_id")
        or raw_alert.get("organ")
        or raw_alert.get("module_path")
        or raw_alert.get("module")
        or ""
    ).strip()
    module_path = str(
        raw_alert.get("module_path") or raw_alert.get("module") or ""
    ).strip()
    raw_callable = raw_alert.get("callable_name") or raw_alert.get("callable")
    callable_name = (
        str(raw_callable).strip()
        if isinstance(raw_callable, str) and raw_callable.strip()
        else None
    )
    reported_reason = str(
        raw_alert.get("reported_reason")
        or raw_alert.get("reason")
        or raw_alert.get("error")
        or raw_alert.get("message")
        or ""
    )
    reported_degraded = bool(raw_alert.get("reported_degraded", True))
    return {
        "organ_id": organ_id,
        "module_path": module_path,
        "callable_name": callable_name,
        "reported_degraded": reported_degraded,
        "reported_reason": reported_reason,
    }


def evaluate_degraded_organ_false_positives(
    alerts: Sequence[Mapping[str, Any] | str],
    probe_evidence: (
        Mapping[str, OrganProbeEvidence] | Sequence[OrganProbeEvidence] | None
    ) = None,
    *,
    run_live_probe: bool = False,
) -> FalsePositiveGuardReport:
    """Cross-check degraded-organ alerts against live import/callable probe evidence.

    Fail-closed contract:
    - An organ is classified ``false_positive_cleared`` ONLY when probe evidence
      exists, ``import_ok`` is True, ``callable_ok`` is True, ``probe_error`` is
      empty/None, and ``probed_at`` is non-empty.
    - All other cases (missing evidence, import failure, missing/non-callable
      target, explicit ``probe_error``, or missing timestamp) remain
      ``confirmed_degraded`` with exact diagnostic text.
    """
    evidence_map = _normalize_probe_map(probe_evidence)
    false_positive_cleared: list[str] = []
    confirmed_degraded: list[str] = []
    decisions: list[OrganFalsePositiveDecision] = []

    for raw_alert in alerts:
        alert = _normalize_alert(raw_alert)
        organ_id = alert["organ_id"]
        module_path = alert["module_path"]
        callable_name = alert["callable_name"]
        reported_degraded = alert["reported_degraded"]
        reported_reason = alert["reported_reason"]

        evidence = evidence_map.get(organ_id)
        if evidence is None and module_path:
            evidence = evidence_map.get(module_path)

        if evidence is None and run_live_probe and module_path:
            evidence = probe_organ_live(
                organ_id=organ_id or module_path,
                module_path=module_path,
                callable_name=callable_name,
                reported_degraded=reported_degraded,
                reported_reason=reported_reason,
            )

        if evidence is None:
            diagnostic = (
                "missing_probe_evidence: fail-closed without valid live corroboration"
            )
            confirmed_degraded.append(organ_id)
            decisions.append(
                OrganFalsePositiveDecision(
                    organ_id=organ_id,
                    module_path=module_path,
                    callable_name=callable_name,
                    classification=CLASSIFICATION_CONFIRMED_DEGRADED,
                    import_ok=False,
                    callable_ok=False,
                    reported_degraded=reported_degraded,
                    reported_reason=reported_reason,
                    diagnostic=diagnostic,
                    probe_error=None,
                    probed_at="",
                )
            )
            continue

        resolved_module = evidence.module_path or module_path
        resolved_callable = (
            evidence.callable_name
            if evidence.callable_name is not None
            else callable_name
        )
        resolved_reason = reported_reason or evidence.reported_reason

        if evidence.probe_error:
            classification = CLASSIFICATION_CONFIRMED_DEGRADED
            diagnostic = f"probe_error: {evidence.probe_error}"
            confirmed_degraded.append(organ_id)
        elif not evidence.import_ok:
            classification = CLASSIFICATION_CONFIRMED_DEGRADED
            diagnostic = f"import_failed: module '{resolved_module}' failed live import"
            confirmed_degraded.append(organ_id)
        elif not evidence.callable_ok:
            target_label = (
                f"{resolved_module}.{resolved_callable}"
                if resolved_callable
                else resolved_module
            )
            classification = CLASSIFICATION_CONFIRMED_DEGRADED
            diagnostic = (
                f"callable_check_failed: '{target_label}' missing or not callable"
            )
            confirmed_degraded.append(organ_id)
        elif not evidence.probed_at.strip():
            classification = CLASSIFICATION_CONFIRMED_DEGRADED
            diagnostic = (
                "uncorroborated_probe: missing probed_at timestamp (fail-closed)"
            )
            confirmed_degraded.append(organ_id)
        else:
            classification = CLASSIFICATION_FALSE_POSITIVE_CLEARED
            diagnostic = (
                "live_probe_passed: module import and callable verification succeeded"
            )
            false_positive_cleared.append(organ_id)

        decisions.append(
            OrganFalsePositiveDecision(
                organ_id=organ_id,
                module_path=resolved_module,
                callable_name=resolved_callable,
                classification=classification,
                import_ok=evidence.import_ok,
                callable_ok=evidence.callable_ok,
                reported_degraded=reported_degraded,
                reported_reason=resolved_reason,
                diagnostic=diagnostic,
                probe_error=evidence.probe_error,
                probed_at=evidence.probed_at,
            )
        )

    return FalsePositiveGuardReport(
        false_positive_cleared=false_positive_cleared,
        confirmed_degraded=confirmed_degraded,
        decisions=decisions,
        all_clear=len(confirmed_degraded) == 0,
        created_at=_utc_now_iso(),
    )


__all__ = [
    "CLASSIFICATION_CONFIRMED_DEGRADED",
    "CLASSIFICATION_FALSE_POSITIVE_CLEARED",
    "FalsePositiveGuardReport",
    "OrganFalsePositiveDecision",
    "OrganProbeEvidence",
    "evaluate_degraded_organ_false_positives",
    "probe_organ_live",
]
