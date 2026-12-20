"""Cockpit anomaly monitor integrating adaptive detection and proposal synthesis."""

from __future__ import annotations

from collections import deque
import re
from typing import Any

from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    AnomalyEvent,
    ProposalSynthesizer,
    validate_identifier,
)


class CockpitAnomalyMonitor:
    """Tracks cockpit/swarm events with adaptive anomaly detection and optional synthesis."""

    def __init__(
        self,
        detector: AdaptiveAnomalyDetector | None = None,
        synthesizer: ProposalSynthesizer | None = None,
        *,
        max_alerts: int = 200,
        auto_synthesize: bool = False,
    ) -> None:
        self.detector = detector if detector is not None else AdaptiveAnomalyDetector()
        self.synthesizer = synthesizer
        self.auto_synthesize = bool(auto_synthesize)
        self._alerts: deque[AnomalyEvent] = deque(maxlen=max_alerts)

    def record_event(self, event: Any) -> AnomalyEvent | None:
        """Observe a SwarmEvent-like object or dict and return any raised AnomalyEvent."""
        if isinstance(event, dict):
            event_type = event.get("event_type")
            timestamp = event.get("timestamp")
        else:
            event_type = getattr(event, "event_type", None)
            timestamp = getattr(event, "timestamp", None)

        if not event_type:
            return None

        event_type_str = str(event_type)
        alert = self.detector.observe(
            event_type_str,
            timestamp=float(timestamp) if timestamp is not None else None,
        )
        if alert is not None:
            self._alerts.append(alert)
            if self.auto_synthesize and self.synthesizer is not None:
                candidate = re.sub(r"[^a-z0-9_]+", "_", event_type_str.lower()).strip("_")
                try:
                    validate_identifier(candidate)
                except ValueError:
                    pass
                else:
                    self.synthesizer.synthesize(
                        candidate,
                        alert,
                        recommendation=alert.message,
                    )
        return alert

    def get_status(self) -> dict[str, Any]:
        """Return detector status augmented with the retained alert count."""
        return {**self.detector.status(), "alert_count": len(self._alerts)}

    def list_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return newest alerts first as serialized dicts."""
        return [a.to_dict() for a in reversed(self._alerts)][: max(0, limit)]

    def list_proposals(self) -> list[dict[str, Any]]:
        """Return synthesized proposals if a synthesizer is configured, else empty list."""
        if self.synthesizer is None:
            return []
        return self.synthesizer.list_proposals()
