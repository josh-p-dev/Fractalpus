"""Cost and ROI accounting helpers for the 4-system adaptive cascade."""

from __future__ import annotations

from fractalpus.cost.roi import (
    DEFAULT_COUNTERFACTUAL_ASSUMPTIONS,
    ROI_SCHEMA_VERSION,
    compute_cascade_roi,
    format_cascade_cost_summary,
)
from fractalpus.cost.swarm_roi_forensics import (
    SWARM_ROI_FORENSICS_SCHEMA_VERSION,
    analyze_swarm_roi_forensics,
    format_swarm_roi_forensics_summary,
)

__all__ = [
    "DEFAULT_COUNTERFACTUAL_ASSUMPTIONS",
    "ROI_SCHEMA_VERSION",
    "SWARM_ROI_FORENSICS_SCHEMA_VERSION",
    "analyze_swarm_roi_forensics",
    "compute_cascade_roi",
    "format_cascade_cost_summary",
    "format_swarm_roi_forensics_summary",
]
