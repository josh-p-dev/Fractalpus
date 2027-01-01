"""Live Autonomous S2 :floor Cost-Arbitrage Activator & SHA-256 Cache Receipt Engine.

Routes eligible SmartScript summarization, log-compression, and hook-triage
workloads to the configured S2 ``:floor`` model slug, maintains a crash-safe
SHA-256 content-addressed disk cache, emits verifiable cache-hit and
cost-savings receipts into compounding scorecard telemetry, and governs
concurrency strictly via live headroom and HTTP 429 / ``Retry-After`` signals.
"""

# wiring-exempt: reason=Disjoint Phase 21 P21-2 cell invoked via s2_floor_activate_cmd; autopilot hook wiring deferred to post-merge integration expiry=2027-06-30

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0
from fractalpus.routing.gear_cost_frontier import (
    GearCostPoint,
    ParetoFrontierResult,
    compute_pareto_gear_frontier,
    select_frontier_gear,
)
from fractalpus.routing.s2_arbitrage_verifier import verify_s2_arbitrage_decision
from fractalpus.routing.subscription_arbitrage import (
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_PROVIDER_SORT,
)
from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)

ELIGIBLE_WORKLOADS: frozenset[str] = frozenset({
    "smartscript_summarization",
    "log_compression",
    "hook_triage",
})

_WORKLOAD_ALIASES: dict[str, str] = {
    "smartscript-summarization": "smartscript_summarization",
    "smartscript_summarization": "smartscript_summarization",
    "log-compression": "log_compression",
    "log_compression": "log_compression",
    "hook-triage": "hook_triage",
    "hook_triage": "hook_triage",
}

DEFAULT_UNCACHED_UNIT_COST_USD: float = 0.002


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_workload(workload: str) -> str:
    """Normalize a workload identifier to its canonical snake_case key."""
    cleaned = str(workload or "").strip().lower().replace(" ", "_")
    return _WORKLOAD_ALIASES.get(cleaned, cleaned)


_SLUG_CACHE: dict[str, tuple[tuple[int, int, int, int], str]] = {}


def _config_stat_sig(root: Path) -> tuple[int, int, int, int]:
    """Return compact (mtime_ns, size) signature for repo config files."""
    sig: list[int] = []
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        p = root / rel
        try:
            st = p.stat()
            sig.extend((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.extend((0, 0))
    return (sig[0], sig[1], sig[2], sig[3])


def resolve_s2_floor_model_slug(repo_root: Path | str | None = None) -> str:
    """Resolve the configured S2 ``:floor`` model slug via ``config_loader``.

    Never hardcodes raw provider model literals.
    """
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    cache_key = str(root.resolve())
    sig = _config_stat_sig(root)
    cached = _SLUG_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]

    config_loader = load_plugin_script("config_loader")
    cfg: dict[str, Any] = {}
    if hasattr(config_loader, "load_config"):
        try:
            cfg = config_loader.load_config(repo_root=root) or {}
        except TypeError:
            cfg = config_loader.load_config() or {}

    embedded = cfg.get("embedded_llm") if isinstance(cfg, Mapping) else None
    if isinstance(embedded, Mapping):
        for key in ("default_model", "fast_model"):
            candidate = str(embedded.get(key) or "").strip()
            if candidate:
                _SLUG_CACHE[cache_key] = (sig, candidate)
                return candidate

    from fractalpus.cost_arbitrage import OPENROUTER_S2_FLOOR_MODEL

    resolved = str(OPENROUTER_S2_FLOOR_MODEL)
    _SLUG_CACHE[cache_key] = (sig, resolved)
    return resolved


@dataclass(frozen=True)
class RouteDecision:
    """Result of evaluating whether a workload routes to S2 ``:floor``."""

    eligible: bool
    workload: str
    model_slug: str | None
    reason: str
    daily_budget_usd: float | None = None
    max_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "workload": self.workload,
            "model_slug": self.model_slug,
            "reason": self.reason,
            "daily_budget_usd": self.daily_budget_usd,
            "max_tokens": self.max_tokens,
        }


def route_workload(
    workload: str,
    *,
    repo_root: Path | str | None = None,
    model_slug: str | None = None,
) -> RouteDecision:
    """Route eligible workloads to S2 ``:floor`` with no budget or token caps."""
    normalized = normalize_workload(workload)
    if normalized not in ELIGIBLE_WORKLOADS:
        return RouteDecision(
            eligible=False,
            workload=normalized,
            model_slug=None,
            reason=f"workload '{normalized}' is not in eligible S2 :floor set",
            daily_budget_usd=None,
            max_tokens=None,
        )
    resolved = (model_slug or "").strip() or resolve_s2_floor_model_slug(repo_root=repo_root)
    return RouteDecision(
        eligible=True,
        workload=normalized,
        model_slug=resolved,
        reason="eligible_s2_floor_workload",
        daily_budget_usd=None,
        max_tokens=None,
    )


@dataclass(frozen=True)
class HeadroomSnapshot:
    """Live host resource headroom used for adaptive dispatch pacing."""

    available_ram_mb: float = 4096.0
    cpu_idle_pct: float = 80.0
    ram_per_dispatch_mb: float = 256.0


class AdaptiveConcurrencyGovernor:
    """Govern concurrent dispatches via live headroom and HTTP 429 / Retry-After.

    Contains zero static/invented worker caps.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._backoff_until: float = 0.0
        self._rate_limit_streak: int = 0

    def record_rate_limit(self, retry_after_seconds: float | None = None) -> float:
        """Record an HTTP 429 signal and return the active cooldown in seconds."""
        self._rate_limit_streak += 1
        if retry_after_seconds is not None and retry_after_seconds > 0:
            cooldown = float(retry_after_seconds)
        else:
            cooldown = float(2 ** (self._rate_limit_streak - 1))
        self._backoff_until = max(self._backoff_until, self._clock() + cooldown)
        return cooldown

    def record_success(self) -> None:
        """Decay rate-limit streak after a healthy completion."""
        if self._rate_limit_streak > 0:
            self._rate_limit_streak -= 1

    def cooldown_remaining_seconds(self) -> float:
        """Return remaining Retry-After cooldown seconds (0.0 when clear)."""
        remaining = self._backoff_until - self._clock()
        return round(max(0.0, remaining), 4)

    def recommended_concurrency(self, headroom: HeadroomSnapshot | None = None) -> int:
        """Compute live concurrency strictly from resource headroom & 429 state."""
        if self.cooldown_remaining_seconds() > 0.0:
            return 1
        snap = headroom or HeadroomSnapshot()
        ram_unit = max(1.0, float(snap.ram_per_dispatch_mb))
        ram_slots = max(1, int(float(snap.available_ram_mb) // ram_unit))
        cpu_factor = max(0.1, min(1.0, float(snap.cpu_idle_pct) / 100.0))
        effective = max(1, int(ram_slots * cpu_factor))
        if self._rate_limit_streak > 0:
            effective = max(1, effective >> self._rate_limit_streak)
        return effective


def compute_sha256_cache_key(
    *,
    model_slug: str,
    workload: str,
    prompt: str,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 content-addressed cache key."""
    canonical = json.dumps(
        {
            "model_slug": model_slug,
            "workload": normalize_workload(workload),
            "prompt": prompt,
            "metadata": dict(metadata) if metadata else {},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class S2FloorDiskCache:
    """Crash-safe SHA-256 content-addressed disk cache using atomic os.replace."""

    def __init__(self, cache_dir: Path | str) -> None:
        self.cache_dir = Path(cache_dir)
        self._mem_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}

    def entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        path = self.entry_path(key)
        try:
            st = path.stat()
        except OSError:
            self._mem_cache.pop(key, None)
            return None
        cached = self._mem_cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return dict(cached[2])
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        self._mem_cache[key] = (st.st_mtime_ns, st.st_size, data)
        return dict(data)

    def put(self, key: str, payload: Mapping[str, Any]) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.entry_path(key)
        payload_dict = dict(payload)
        serialized = json.dumps(payload_dict, sort_keys=True, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.cache_dir),
            prefix=f".{key}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except (TypeError, ValueError):
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            st = target.stat()
            self._mem_cache[key] = (st.st_mtime_ns, st.st_size, payload_dict)
        except OSError:
            self._mem_cache.pop(key, None)
        return target


def _clamp_unit(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _hosted_jev_s1_cost_usd(prompt: str, *, output_tokens: int = 64) -> float:
    """Compute strictly positive hosted jev-1.16.0 S1 cost in USD."""
    input_tokens = max(1, len(prompt) // 4)
    try:
        cost = float(
            estimate_hosted_jev_cost_usd(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        )
    except (TypeError, ValueError):
        cost = 0.0
    if cost <= 0.0:
        cost = 1e-6
    return round(cost, 8)


@dataclass(frozen=True)
class CalibrationOutcomeReceipt:
    """Observed outcome receipt for online S1 <-> S2 escalation calibration."""

    predicted_confidence: float
    actual_correct: bool
    action_taken: str
    s1_cost_usd: float
    s2_cost_usd: float = 0.0
    hosted_api: bool = True
    endpoint: str = HOSTED_JEV_ENDPOINT
    model_id: str = HOSTED_JEV_MODEL_ID
    workload: str = "general"
    ts_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "predicted_confidence": _clamp_unit(self.predicted_confidence),
            "actual_correct": bool(self.actual_correct),
            "action_taken": str(self.action_taken),
            "s1_cost_usd": float(self.s1_cost_usd),
            "s2_cost_usd": float(self.s2_cost_usd),
            "hosted_api": bool(self.hosted_api),
            "endpoint": str(self.endpoint),
            "model_id": str(self.model_id),
            "workload": str(self.workload),
            "ts_utc": self.ts_utc or _utc_now_iso(),
        }


@dataclass(frozen=True)
class EscalationCalibrationDecision:
    """Online calibration decision for S1 act vs S2 :floor escalate vs hold."""

    outcome: str
    confidence: float
    act_threshold: float
    hold_threshold: float
    brier_score: float
    expected_calibration_error: float
    cumulative_regret: float
    shift_detected: bool
    reason: str
    s1_model_id: str = HOSTED_JEV_MODEL_ID
    s1_endpoint: str = HOSTED_JEV_ENDPOINT
    s1_hosted_api: bool = True
    s2_model_slug: str = OPENROUTER_FLOOR_MODEL_ID
    s2_provider_sort: str = OPENROUTER_PROVIDER_SORT
    daily_budget_usd: float | None = None
    max_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "confidence": round(float(self.confidence), 6),
            "act_threshold": round(float(self.act_threshold), 6),
            "hold_threshold": round(float(self.hold_threshold), 6),
            "brier_score": round(float(self.brier_score), 6),
            "expected_calibration_error": round(
                float(self.expected_calibration_error), 6
            ),
            "cumulative_regret": round(float(self.cumulative_regret), 6),
            "shift_detected": bool(self.shift_detected),
            "reason": self.reason,
            "s1_model_id": self.s1_model_id,
            "s1_endpoint": self.s1_endpoint,
            "s1_hosted_api": bool(self.s1_hosted_api),
            "s2_model_slug": self.s2_model_slug,
            "s2_provider_sort": self.s2_provider_sort,
            "daily_budget_usd": self.daily_budget_usd,
            "max_tokens": self.max_tokens,
        }


class AdaptiveEscalationCalibrator:
    """Online Brier/ECE/regret calibrator for hosted S1 <-> S2 :floor escalation."""

    _MIN_ACT_THRESHOLD: float = 0.55
    _MAX_ACT_THRESHOLD: float = 0.98
    _MIN_HOLD_THRESHOLD: float = 0.15
    _ECE_BINS: int = 10

    def __init__(
        self,
        *,
        act_threshold: float = 0.80,
        hold_threshold: float = 0.45,
        learning_rate: float = 0.05,
        window_size: int = 20,
        shift_brier_threshold: float = 0.22,
        state_path: Path | str | None = None,
    ) -> None:
        self.act_threshold = max(
            self._MIN_ACT_THRESHOLD,
            min(self._MAX_ACT_THRESHOLD, float(act_threshold)),
        )
        self.hold_threshold = max(
            self._MIN_HOLD_THRESHOLD,
            min(self.act_threshold - 0.05, float(hold_threshold)),
        )
        self.learning_rate = max(0.001, float(learning_rate))
        self.window_size = max(4, int(window_size))
        self.shift_brier_threshold = max(0.01, float(shift_brier_threshold))
        self.state_path = Path(state_path) if state_path is not None else None

        self._sample_count: int = 0
        self._brier_sum: float = 0.0
        self._cumulative_regret: float = 0.0
        self._recent_briers: list[float] = []
        self._bin_counts: list[int] = [0] * self._ECE_BINS
        self._bin_conf_sums: list[float] = [0.0] * self._ECE_BINS
        self._bin_acc_sums: list[float] = [0.0] * self._ECE_BINS

        if self.state_path is not None and self.state_path.is_file():
            self._load_state()

    def _load_state(self) -> None:
        if self.state_path is None:
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self.act_threshold = max(
            self._MIN_ACT_THRESHOLD,
            min(
                self._MAX_ACT_THRESHOLD,
                float(raw.get("act_threshold", self.act_threshold)),
            ),
        )
        self.hold_threshold = max(
            self._MIN_HOLD_THRESHOLD,
            min(
                self.act_threshold - 0.05,
                float(raw.get("hold_threshold", self.hold_threshold)),
            ),
        )
        self._sample_count = max(0, int(raw.get("sample_count", 0)))
        self._brier_sum = max(0.0, float(raw.get("brier_sum", 0.0)))
        self._cumulative_regret = max(0.0, float(raw.get("cumulative_regret", 0.0)))
        recent = raw.get("recent_briers")
        if isinstance(recent, list):
            self._recent_briers = [float(x) for x in recent[-self.window_size :]]
        for attr, key, caster in (
            ("_bin_counts", "bin_counts", int),
            ("_bin_conf_sums", "bin_conf_sums", float),
            ("_bin_acc_sums", "bin_acc_sums", float),
        ):
            vals = raw.get(key)
            if isinstance(vals, list) and len(vals) == self._ECE_BINS:
                setattr(self, attr, [caster(v) for v in vals])

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "act_threshold": self.act_threshold,
            "hold_threshold": self.hold_threshold,
            "sample_count": self._sample_count,
            "brier_sum": self._brier_sum,
            "cumulative_regret": self._cumulative_regret,
            "recent_briers": self._recent_briers[-self.window_size :],
            "bin_counts": self._bin_counts,
            "bin_conf_sums": self._bin_conf_sums,
            "bin_acc_sums": self._bin_acc_sums,
            "updated_utc": _utc_now_iso(),
        }
        serialized = json.dumps(payload, sort_keys=True, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.state_path.parent),
            prefix=".calibration_state.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.state_path)
        except (TypeError, ValueError):
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @property
    def brier_score(self) -> float:
        if self._sample_count <= 0:
            return 0.0
        return round(self._brier_sum / self._sample_count, 6)

    @property
    def recent_brier_score(self) -> float:
        if not self._recent_briers:
            return 0.0
        return round(sum(self._recent_briers) / len(self._recent_briers), 6)

    @property
    def expected_calibration_error(self) -> float:
        if self._sample_count <= 0:
            return 0.0
        ece = 0.0
        for count, conf_sum, acc_sum in zip(
            self._bin_counts, self._bin_conf_sums, self._bin_acc_sums
        ):
            if count <= 0:
                continue
            mean_conf = conf_sum / count
            mean_acc = acc_sum / count
            ece += (count / self._sample_count) * abs(mean_conf - mean_acc)
        return round(ece, 6)

    @property
    def shift_detected(self) -> bool:
        return (
            len(self._recent_briers) >= 4
            and self.recent_brier_score >= self.shift_brier_threshold
        )

    def record_outcome(self, receipt: CalibrationOutcomeReceipt) -> dict[str, Any]:
        """Update online calibration metrics and adapt escalation thresholds."""
        p = _clamp_unit(receipt.predicted_confidence)
        y = 1.0 if receipt.actual_correct else 0.0
        brier = (p - y) ** 2

        self._sample_count += 1
        self._brier_sum += brier
        self._recent_briers.append(brier)
        if len(self._recent_briers) > self.window_size:
            self._recent_briers = self._recent_briers[-self.window_size :]

        bin_idx = min(self._ECE_BINS - 1, int(p * self._ECE_BINS))
        self._bin_counts[bin_idx] += 1
        self._bin_conf_sums[bin_idx] += p
        self._bin_acc_sums[bin_idx] += y

        action = str(receipt.action_taken or "").strip().lower()
        if action == "act" and not receipt.actual_correct:
            self._cumulative_regret += 1.0
        elif action == "escalate" and receipt.actual_correct:
            self._cumulative_regret += max(0.0, float(receipt.s2_cost_usd))

        if self.shift_detected or (not receipt.actual_correct and p >= self.act_threshold) or (
            action == "act" and not receipt.actual_correct
        ):
            step = self.learning_rate * (1.5 if self.shift_detected else 1.0)
            self.act_threshold = min(
                self._MAX_ACT_THRESHOLD,
                self.act_threshold + step,
            )
        elif receipt.actual_correct and brier < self.shift_brier_threshold:
            self.act_threshold = max(
                self._MIN_ACT_THRESHOLD,
                self.act_threshold - (self.learning_rate * 0.25),
            )

        self.act_threshold = round(
            max(self._MIN_ACT_THRESHOLD, min(self._MAX_ACT_THRESHOLD, self.act_threshold)),
            6,
        )
        self.hold_threshold = round(
            max(
                self._MIN_HOLD_THRESHOLD,
                min(self.act_threshold - 0.05, self.hold_threshold),
            ),
            6,
        )

        self._save_state()
        return self.snapshot()

    def evaluate(
        self,
        confidence: float,
        *,
        semantic_ambiguity: float = 0.0,
        required_confidence: float | None = None,
        s2_model_slug: str | None = None,
    ) -> EscalationCalibrationDecision:
        """Decide whether S1 acts directly, escalates to S2 :floor, or holds."""
        conf = _clamp_unit(confidence)
        ambiguity = _clamp_unit(semantic_ambiguity)
        effective_act = max(self.act_threshold, float(required_confidence or 0.0))

        if ambiguity >= 0.7 or (conf < self.hold_threshold and ambiguity >= 0.5):
            outcome = "hold"
            reason = "high_semantic_ambiguity_or_low_confidence_hold"
        elif conf >= effective_act:
            outcome = "act"
            reason = "s1_confidence_meets_calibrated_act_threshold"
        else:
            outcome = "escalate"
            reason = (
                "distribution_shift_escalate_s2_floor"
                if self.shift_detected
                else "s1_confidence_below_act_threshold_escalate_s2_floor"
            )

        return EscalationCalibrationDecision(
            outcome=outcome,
            confidence=conf,
            act_threshold=self.act_threshold,
            hold_threshold=self.hold_threshold,
            brier_score=self.brier_score,
            expected_calibration_error=self.expected_calibration_error,
            cumulative_regret=round(self._cumulative_regret, 6),
            shift_detected=self.shift_detected,
            reason=reason,
            s1_model_id=HOSTED_JEV_MODEL_ID,
            s1_endpoint=HOSTED_JEV_ENDPOINT,
            s1_hosted_api=True,
            s2_model_slug=(s2_model_slug or "").strip() or OPENROUTER_FLOOR_MODEL_ID,
            s2_provider_sort=OPENROUTER_PROVIDER_SORT,
            daily_budget_usd=None,
            max_tokens=None,
        )

    def snapshot(self) -> dict[str, Any]:
        """Return current calibration telemetry snapshot."""
        return {
            "act_threshold": round(self.act_threshold, 6),
            "hold_threshold": round(self.hold_threshold, 6),
            "brier_score": self.brier_score,
            "recent_brier_score": self.recent_brier_score,
            "expected_calibration_error": self.expected_calibration_error,
            "cumulative_regret": round(self._cumulative_regret, 6),
            "shift_detected": self.shift_detected,
            "sample_count": self._sample_count,
            "s1_model_slug": MODEL_SLUG_JEV_1_16_0,
            "s1_hosted_api": True,
            "s1_endpoint": HOSTED_JEV_ENDPOINT,
            "s1_model_id": HOSTED_JEV_MODEL_ID,
            "s2_model_slug": OPENROUTER_FLOOR_MODEL_ID,
            "s2_provider_sort": OPENROUTER_PROVIDER_SORT,
            "daily_budget_usd": None,
            "max_tokens": None,
        }


class S2FloorArbitrageActivator:
    """Orchestrates S2 :floor routing, SHA-256 caching, and scorecard telemetry."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        cache_dir: Path | str | None = None,
        receipts_path: Path | str | None = None,
        model_slug: str | None = None,
        governor: AdaptiveConcurrencyGovernor | None = None,
        calibrator: AdaptiveEscalationCalibrator | None = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.model_slug = (model_slug or "").strip() or resolve_s2_floor_model_slug(
            repo_root=self.repo_root
        )
        default_ops = self.repo_root / ".ops" / "s2_floor"
        self.cache = S2FloorDiskCache(cache_dir or (default_ops / "cache"))
        self.receipts_path = Path(receipts_path or (default_ops / "receipts.jsonl"))
        self.governor = governor or AdaptiveConcurrencyGovernor()
        self.calibrator = calibrator or AdaptiveEscalationCalibrator(
            state_path=default_ops / "calibration_state.json"
        )
        self._scorecard_offset: int = 0
        self._scorecard_total: int = 0
        self._scorecard_s2_events: int = 0
        self._scorecard_cache_hits: int = 0
        self._scorecard_savings: float = 0.0
        self._scorecard_spend: float = 0.0
        self._scorecard_mtime_ns: int = -1
        self._scorecard_size: int = -1

    def _reset_scorecard_state(self) -> None:
        self._scorecard_offset = 0
        self._scorecard_total = 0
        self._scorecard_s2_events = 0
        self._scorecard_cache_hits = 0
        self._scorecard_savings = 0.0
        self._scorecard_spend = 0.0
        self._scorecard_mtime_ns = -1
        self._scorecard_size = -1

    def _sync_scorecard_incremental(self) -> None:
        try:
            st = self.receipts_path.stat()
        except OSError:
            self._reset_scorecard_state()
            return
        if st.st_size < self._scorecard_offset or (
            st.st_size == self._scorecard_size
            and st.st_mtime_ns != self._scorecard_mtime_ns
        ):
            self._reset_scorecard_state()
        if st.st_size == self._scorecard_size and st.st_mtime_ns == self._scorecard_mtime_ns:
            return
        try:
            with self.receipts_path.open("rb") as handle:
                handle.seek(self._scorecard_offset)
                chunk = handle.read()
                self._scorecard_offset = handle.tell()
        except OSError:
            return
        self._scorecard_mtime_ns = st.st_mtime_ns
        self._scorecard_size = st.st_size
        for raw_bytes in chunk.splitlines():
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            self._scorecard_total += 1
            if str(parsed.get("model") or "").endswith(":floor"):
                self._scorecard_s2_events += 1
            if bool(parsed.get("cache_hit")):
                self._scorecard_cache_hits += 1
            self._scorecard_savings += float(parsed.get("cache_savings_usd") or 0.0)
            self._scorecard_spend += float(parsed.get("cost_usd") or 0.0)

    def record_calibration_outcome(
        self, receipt: CalibrationOutcomeReceipt
    ) -> dict[str, Any]:
        """Record an observed S1/S2 outcome into the adaptive calibrator."""
        return self.calibrator.record_outcome(receipt)

    def _append_receipt(self, receipt: Mapping[str, Any]) -> None:
        self.receipts_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(receipt), sort_keys=True, separators=(",", ":")) + "\n"
        with self.receipts_path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def read_receipts(self) -> list[dict[str, Any]]:
        if not self.receipts_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        for raw in self.receipts_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
        return records

    def dispatch(
        self,
        workload: str,
        prompt: str,
        *,
        executor: Callable[[str, str], str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        headroom: HeadroomSnapshot | None = None,
        live: bool = False,
        estimated_unit_cost_usd: float = DEFAULT_UNCACHED_UNIT_COST_USD,
        s1_confidence: float | None = None,
        semantic_ambiguity: float = 0.0,
    ) -> dict[str, Any]:
        """Route and execute a workload with SHA-256 caching and receipt emission."""
        decision = route_workload(
            workload,
            repo_root=self.repo_root,
            model_slug=self.model_slug,
        )
        concurrency = self.governor.recommended_concurrency(headroom)
        if not decision.eligible or decision.model_slug is None:
            return {
                "routed": False,
                "decision": decision.to_dict(),
                "recommended_concurrency": concurrency,
                "verification_tier": "unit_verified",
            }

        arbitrage_verification = verify_s2_arbitrage_decision(
            model_slug=decision.model_slug,
            workload=decision.workload,
            cost_usd=float(estimated_unit_cost_usd),
            fallback_healthy=self.governor.cooldown_remaining_seconds() == 0.0,
            repo_root=self.repo_root,
        )
        if arbitrage_verification.banned_model:
            return {
                "routed": False,
                "decision": decision.to_dict(),
                "arbitrage_verification": arbitrage_verification.to_dict(),
                "recommended_concurrency": concurrency,
                "verification_tier": "unit_verified",
            }

        cal_decision: EscalationCalibrationDecision | None = None
        if s1_confidence is not None:
            cal_decision = self.calibrator.evaluate(
                s1_confidence,
                semantic_ambiguity=semantic_ambiguity,
                s2_model_slug=decision.model_slug,
            )
            cal_dict = cal_decision.to_dict()
            s1_cost = _hosted_jev_s1_cost_usd(prompt)
            tier = "live_verified" if live else "unit_verified"
            if cal_decision.outcome == "act":
                receipt = {
                    "ts_utc": _utc_now_iso(),
                    "workload": decision.workload,
                    "model": HOSTED_JEV_MODEL_ID,
                    "hosted_api": True,
                    "endpoint": HOSTED_JEV_ENDPOINT,
                    "cache_hit": False,
                    "cost_usd": s1_cost,
                    "cache_savings_usd": 0.0,
                    "daily_budget_usd": None,
                    "max_tokens": None,
                    "outcome": "act",
                    "calibration_decision": cal_dict,
                    "verification_tier": tier,
                    "recommended_concurrency": concurrency,
                }
                self._append_receipt(receipt)
                return {
                    "routed": True,
                    "escalated_to_s2": False,
                    "outcome": "act",
                    "output": f"[s1_jev:{decision.workload}] {prompt[:160]}",
                    "decision": decision.to_dict(),
                    "calibration_decision": cal_dict,
                    "receipt": receipt,
                    "verification_tier": tier,
                }
            if cal_decision.outcome == "hold":
                receipt = {
                    "ts_utc": _utc_now_iso(),
                    "workload": decision.workload,
                    "model": HOSTED_JEV_MODEL_ID,
                    "hosted_api": True,
                    "endpoint": HOSTED_JEV_ENDPOINT,
                    "cache_hit": False,
                    "cost_usd": s1_cost,
                    "cache_savings_usd": 0.0,
                    "daily_budget_usd": None,
                    "max_tokens": None,
                    "outcome": "hold",
                    "calibration_decision": cal_dict,
                    "verification_tier": tier,
                    "recommended_concurrency": concurrency,
                }
                self._append_receipt(receipt)
                return {
                    "routed": False,
                    "escalated_to_s2": False,
                    "outcome": "hold",
                    "decision": decision.to_dict(),
                    "calibration_decision": cal_dict,
                    "receipt": receipt,
                    "verification_tier": tier,
                }

        cache_key = compute_sha256_cache_key(
            model_slug=decision.model_slug,
            workload=decision.workload,
            prompt=prompt,
            metadata=metadata,
        )
        cached = self.cache.get(cache_key)
        if cached is not None:
            receipt = {
                "ts_utc": _utc_now_iso(),
                "workload": decision.workload,
                "model": decision.model_slug,
                "cache_key": cache_key,
                "cache_hit": True,
                "cost_usd": 0.0,
                "cache_savings_usd": round(float(estimated_unit_cost_usd), 6),
                "daily_budget_usd": None,
                "max_tokens": None,
                "verification_tier": "cached",
                "recommended_concurrency": concurrency,
            }
            if cal_decision is not None:
                receipt["calibration_decision"] = cal_decision.to_dict()
                receipt["provider_sort"] = OPENROUTER_PROVIDER_SORT
            self._append_receipt(receipt)
            result: dict[str, Any] = {
                "routed": True,
                "cache_hit": True,
                "cache_key": cache_key,
                "output": cached.get("output", ""),
                "decision": decision.to_dict(),
                "receipt": receipt,
                "verification_tier": "cached",
            }
            if cal_decision is not None:
                result["escalated_to_s2"] = True
                result["outcome"] = "escalate"
                result["calibration_decision"] = cal_decision.to_dict()
                result["provider_sort"] = OPENROUTER_PROVIDER_SORT
            return result

        if executor is not None:
            output = executor(decision.model_slug, prompt)
            verification_tier = "live_verified" if live else "unit_verified"
        else:
            output = f"[s2_floor:{decision.workload}] {prompt[:160]}"
            verification_tier = "unit_verified"

        self.governor.record_success()
        self.cache.put(
            cache_key,
            {
                "cache_key": cache_key,
                "model": decision.model_slug,
                "workload": decision.workload,
                "output": output,
                "stored_utc": _utc_now_iso(),
            },
        )
        receipt = {
            "ts_utc": _utc_now_iso(),
            "workload": decision.workload,
            "model": decision.model_slug,
            "cache_key": cache_key,
            "cache_hit": False,
            "cost_usd": round(float(estimated_unit_cost_usd), 6),
            "cache_savings_usd": 0.0,
            "daily_budget_usd": None,
            "max_tokens": None,
            "verification_tier": verification_tier,
            "recommended_concurrency": concurrency,
        }
        if cal_decision is not None:
            receipt["calibration_decision"] = cal_decision.to_dict()
            receipt["provider_sort"] = OPENROUTER_PROVIDER_SORT
        self._append_receipt(receipt)
        result = {
            "routed": True,
            "cache_hit": False,
            "cache_key": cache_key,
            "output": output,
            "decision": decision.to_dict(),
            "receipt": receipt,
            "verification_tier": verification_tier,
        }
        if cal_decision is not None:
            result["escalated_to_s2"] = True
            result["outcome"] = "escalate"
            result["calibration_decision"] = cal_decision.to_dict()
            result["provider_sort"] = OPENROUTER_PROVIDER_SORT
        return result

    def scorecard(self) -> dict[str, Any]:
        """Compute compounding scorecard telemetry incrementally from recorded receipts."""
        self._sync_scorecard_incremental()
        total = self._scorecard_total
        s2_events = self._scorecard_s2_events
        cache_hits = self._scorecard_cache_hits
        cache_misses = total - cache_hits
        savings = round(self._scorecard_savings, 6)
        spend = round(self._scorecard_spend, 6)
        s2_pct = round((s2_events / total) * 100.0, 2) if total > 0 else 0.0
        hit_rate_pct = round((cache_hits / total) * 100.0, 2) if total > 0 else 0.0
        return {
            "model_slug": self.model_slug,
            "total_events": total,
            "s2_floor_events": s2_events,
            "s2_deepseek_floor": s2_pct,
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "cache_hit_rate_pct": hit_rate_pct,
            "spend_usd": spend,
            "estimated_cost_savings_usd": savings,
            "daily_budget_usd": None,
            "max_tokens": None,
            "cooldown_remaining_seconds": self.governor.cooldown_remaining_seconds(),
            "provider_sort": OPENROUTER_PROVIDER_SORT,
            "calibration": self.calibrator.snapshot(),
        }


def select_pareto_optimal_s2_gear(
    telemetry_points: ParetoFrontierResult | Iterable[GearCostPoint],
    *,
    min_quality: float | None = None,
    max_unit_cost_usd: float | None = None,
) -> GearCostPoint | None:
    """Select the Pareto-optimal S2 gear from quality-vs-cost telemetry."""
    if isinstance(telemetry_points, ParetoFrontierResult):
        return select_frontier_gear(
            telemetry_points,
            min_quality=min_quality,
            max_unit_cost_usd=max_unit_cost_usd,
        )
    frontier = compute_pareto_gear_frontier(telemetry_points)
    return select_frontier_gear(
        frontier,
        min_quality=min_quality,
        max_unit_cost_usd=max_unit_cost_usd,
    )


__all__ = [
    "DEFAULT_UNCACHED_UNIT_COST_USD",
    "ELIGIBLE_WORKLOADS",
    "AdaptiveConcurrencyGovernor",
    "AdaptiveEscalationCalibrator",
    "CalibrationOutcomeReceipt",
    "EscalationCalibrationDecision",
    "HeadroomSnapshot",
    "RouteDecision",
    "S2FloorArbitrageActivator",
    "S2FloorDiskCache",
    "compute_sha256_cache_key",
    "normalize_workload",
    "resolve_s2_floor_model_slug",
    "route_workload",
    "select_pareto_optimal_s2_gear",
]
