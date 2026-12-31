"""Shared visual gate constants, magic bytes, and dataclass contracts."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

try:
    from scripts.org_vitals import SEMVER_3_0_0
except Exception:
    try:
        from fractalpus.vitals.common import SEMVER_3_0_0
    except Exception:
        SEMVER_3_0_0 = "3.0.0"


IMMUTABLE_WALLS: frozenset[str] = frozenset(
    {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
)


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


_JPEG_MAGIC = b"\xff\xd8\xff"


_BROKEN_LINK_RE = re.compile(r"^(?:#|javascript:|about:blank)?$", re.IGNORECASE)


@dataclass
class VisualPrGateConfig:
    """Configuration for :class:`VisualPrGate`."""

    tile_grid: tuple[int, int] | None = None
    overlap_ratio: float = 0.20
    tile_diff_threshold: float = 0.02
    ssim_min_threshold: float = 0.92
    confidence_threshold: float = 0.85
    roi_shift_tolerance_px: int = 4
    paid_budget_usd: float = 0.0
    kill_switch_path: str | Path | None = None
    ghost_hands_cli_bin: str | Path | None = None
    hwnd: str | None = None
    allow_tier3_vlm: bool = False
    dhash_max_hamming: int = 4
    daemon_client: Any | None = None


@dataclass(frozen=True)
class TileDiffResult:
    """Per-tile perceptual diff metrics from Tier 1/Tier 2."""

    tile_id: str
    bbox_px: tuple[int, int, int, int]
    mean_abs_diff: float
    ssim_proxy: float
    ncc_score: float
    mutated: bool
    shift_px: tuple[int, int] = (0, 0)
    dhash_hamming: int = 0


@dataclass
class VisualPrReceipt:
    """Cryptographic zero-stealth audit receipt for a Visual PR Gate run."""

    schema_version: str = "1.0"
    verdict: str = "PASS"
    mode: str = "headless_ci"
    baseline_sha256: str = ""
    candidate_sha256: str = ""
    tiles_total: int = 0
    tiles_pruned: int = 0
    prune_ratio: float = 0.0
    mutated_tiles: list[TileDiffResult] = field(default_factory=list)
    tier0_passed: bool = True
    tier0_findings: list[str] = field(default_factory=list)
    tier1_confidence: float = 1.0
    tier2_roi_shifts: dict[str, tuple[int, int]] = field(default_factory=dict)
    tier3_escalated: bool = False
    tier3_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    kill_switch_clear: bool = True
    zero_stealth_verified: bool = True
    dxgi_probe: dict[str, Any] | None = None
    markdown_table: str = ""
    timestamp_utc: str = ""
    execution_kind: str = EXECUTION_KIND_LOCAL
    dhash_pruned_tiles: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class R7OracleResult:
    """Result of an R7 before/after visual diff oracle evaluation."""

    verdict: str
    reason: str
    provenance_verified: bool
    before_sha256: str
    after_sha256: str
    before_call_id: str | None
    after_call_id: str | None
    parent_event_id: str | None
    diff_metrics: dict[str, Any]
    outcome_emitted: bool
    outcome_path: str | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize oracle result to a JSON-compatible dictionary."""
        return asdict(self)
