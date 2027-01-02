from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import statistics
import tempfile
import time
from typing import Any, Callable
import uuid

IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")

SMARTSCRIPT_3GEAR_SCHEMA = "SmartScriptGate3GearV1"


def build_smartscript_3gear_gate(
    *,
    s0_invariant: str = "deterministic_ast_and_schema_check",
    s1_model: str = "jev-1.16.0",
    s1_confidence_threshold: float = 0.70,
    s2_model: str = "deepseek-v4.1-flash-1214:floor",
    s2_role: str = "synthesis_and_ephemeral_harness",
) -> dict[str, Any]:
    """Build a 3-gear SmartScript gate descriptor (S0 invariant + S1 Jev + S2 DeepSeek)."""
    thresh = float(s1_confidence_threshold)
    if not math.isfinite(thresh) or not (0.0 <= thresh <= 1.0):
        raise ValueError("s1_confidence_threshold must be finite and in [0.0, 1.0]")
    return {
        "schema_version": SMARTSCRIPT_3GEAR_SCHEMA,
        "s0": {
            "gear": "S0",
            "engine": "deterministic_blood_or_python_invariant",
            "check": str(s0_invariant).strip() or "deterministic_ast_and_schema_check",
        },
        "s1": {
            "gear": "S1",
            "engine": str(s1_model),
            "role": "calibrated_gating_and_confidence_scoring",
            "confidence_threshold": thresh,
        },
        "s2": {
            "gear": "S2",
            "engine": str(s2_model),
            "role": str(s2_role),
        },
    }

_ORGAN_ID = "fractalpus.rsi.anomaly_and_synthesis"
_CONSUMER_ID = "fractalpus.rsi.loop_and_autopr_consumer"
_SURFACE = "post_tool_use"
_EVENT = "rsi.anomaly_synthesis.proposal_emitted"


def _emit_rsi_decision_effect(
    *,
    event: str = _EVENT,
    surface: str = _SURFACE,
    consumer_id: str = _CONSUMER_ID,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def validate_identifier(name: str) -> str:
    """Strictly validate an identifier name before using it in filenames or keys."""
    if not isinstance(name, str) or IDENTIFIER_RE.fullmatch(name) is None:
        raise ValueError(
            f"Invalid identifier {name!r}: must match {IDENTIFIER_RE.pattern}"
        )
    return name


@dataclass
class AnomalyEvent:
    event_type: str
    count: int
    window_s: float
    baseline_mode: str
    score: float
    threshold: float
    timestamp: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AdaptiveAnomalyDetector:
    """Sliding-window anomaly detector with warmup fallback and per-event cooldowns."""

    def __init__(
        self,
        *,
        warmup_min_samples: int = 100,
        warmup_min_seconds: float = 86400.0,
        min_count_floor: int = 3,
        window_seconds: float = 60.0,
        cooldown_seconds: float = 60.0,
        fallback_rate_threshold: int = 5,
        adaptive_z_threshold: float = 3.0,
        clock: Callable[[], float] | None = None,
        ops_dir: str | Path | None = None,
    ) -> None:
        if isinstance(warmup_min_samples, bool) or not isinstance(warmup_min_samples, int) or warmup_min_samples < 0:
            raise ValueError("warmup_min_samples must be an int >= 0")
        if not math.isfinite(warmup_min_seconds) or warmup_min_seconds < 0:
            raise ValueError("warmup_min_seconds must be finite and >= 0")
        if isinstance(min_count_floor, bool) or not isinstance(min_count_floor, int) or min_count_floor < 1:
            raise ValueError("min_count_floor must be an int >= 1")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError("window_seconds must be finite and > 0")
        if not math.isfinite(cooldown_seconds) or cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be finite and >= 0")
        if isinstance(fallback_rate_threshold, bool) or not isinstance(fallback_rate_threshold, int) or fallback_rate_threshold < 1:
            raise ValueError("fallback_rate_threshold must be an int >= 1")
        if not math.isfinite(adaptive_z_threshold) or adaptive_z_threshold <= 0:
            raise ValueError("adaptive_z_threshold must be finite and > 0")

        self.warmup_min_samples = warmup_min_samples
        self.warmup_min_seconds = float(warmup_min_seconds)
        self.min_count_floor = min_count_floor
        self.window_seconds = float(window_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.fallback_rate_threshold = fallback_rate_threshold
        self.adaptive_z_threshold = float(adaptive_z_threshold)

        self._clock = clock if clock is not None else time.time
        self._ops_dir = ops_dir
        self._started_at = float(self._clock())
        self._windows: dict[str, deque[float]] = {}
        self._baseline: dict[str, deque[float]] = {}
        self._sample_count: int = 0
        self._last_bucket: dict[str, int] = {}
        self._bucket_count: dict[str, float] = {}
        self._cooldowns: dict[str, float] = {}

    def _mode_at(self, now: float) -> str:
        if (
            self._sample_count >= self.warmup_min_samples
            or (now - self._started_at) >= self.warmup_min_seconds
        ):
            return "adaptive"
        return "fallback"

    def mode(self, event_type: str | None = None) -> str:
        return self._mode_at(float(self._clock()))

    def record_baseline_sample(
        self,
        event_type: str,
        window_count: float,
        *,
        timestamp: float | None = None,
    ) -> None:
        if isinstance(window_count, bool) or not isinstance(window_count, (int, float)):
            raise ValueError("window_count must be a finite number >= 0")
        wc = float(window_count)
        if not math.isfinite(wc) or wc < 0:
            raise ValueError("window_count must be finite and >= 0")
        baseline = self._baseline.setdefault(event_type, deque(maxlen=1000))
        baseline.append(wc)
        self._sample_count += 1

    def observe(
        self,
        event_type: str,
        *,
        timestamp: float | None = None,
        value: float = 1.0,
    ) -> AnomalyEvent | None:
        now = float(self._clock()) if timestamp is None else float(timestamp)
        val = float(value)
        if not math.isfinite(now):
            raise ValueError("timestamp must be finite")
        if not math.isfinite(val):
            raise ValueError("value must be finite")

        bucket = int(now // self.window_seconds)
        if event_type in self._last_bucket and bucket > self._last_bucket[event_type]:
            baseline = self._baseline.setdefault(event_type, deque(maxlen=1000))
            baseline.append(self._bucket_count[event_type])
            self._sample_count += 1
            self._bucket_count[event_type] = 0.0
        self._last_bucket[event_type] = bucket
        next_bucket_total = self._bucket_count.get(event_type, 0.0) + val
        if not math.isfinite(next_bucket_total):
            raise ValueError("bucket total must remain finite")
        self._bucket_count[event_type] = next_bucket_total

        dq = self._windows.setdefault(event_type, deque())
        dq.append(now)
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()

        count = len(dq)
        if count < self.min_count_floor:
            return None

        if now < self._cooldowns.get(event_type, float("-inf")):
            _emit_rsi_decision_effect(
                activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:AdaptiveAnomalyDetector.observe",
                before=f"count={count}",
                after="no_anomaly_emitted",
                receipt_id=f"anomaly_eval:{event_type}:{int(now)}",
                effective=False,
                ops_dir=self._ops_dir,
            )
            return None

        active_mode = self._mode_at(now)
        if active_mode == "fallback":
            fallback_threshold = max(self.min_count_floor, self.fallback_rate_threshold)
            score = float(count)
            threshold = float(fallback_threshold)
            if count < fallback_threshold:
                _emit_rsi_decision_effect(
                    activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:AdaptiveAnomalyDetector.observe",
                    before=f"count={count}",
                    after="no_anomaly_emitted",
                    receipt_id=f"anomaly_eval:{event_type}:{int(now)}",
                    effective=False,
                    ops_dir=self._ops_dir,
                )
                return None
            message = (
                f"Anomaly detected for {event_type!r} in fallback mode: "
                f"count={count} >= threshold={fallback_threshold} "
                f"over {self.window_seconds:.1f}s"
            )
        else:
            samples = list(self._baseline.get(event_type, ()))
            if not samples:
                _emit_rsi_decision_effect(
                    activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:AdaptiveAnomalyDetector.observe",
                    before=f"count={count}",
                    after="no_anomaly_emitted",
                    receipt_id=f"anomaly_eval:{event_type}:{int(now)}",
                    effective=False,
                    ops_dir=self._ops_dir,
                )
                return None
            mean = statistics.fmean(samples)
            raw_std = statistics.pstdev(samples) if len(samples) >= 2 else 0.0
            std = max(raw_std, 1.0)
            z = (count - mean) / std
            score = z
            if not (
                math.isfinite(mean)
                and math.isfinite(raw_std)
                and math.isfinite(z)
                and math.isfinite(score)
            ):
                return None
            threshold = float(self.adaptive_z_threshold)
            if z < self.adaptive_z_threshold:
                _emit_rsi_decision_effect(
                    activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:AdaptiveAnomalyDetector.observe",
                    before=f"count={count}",
                    after="no_anomaly_emitted",
                    receipt_id=f"anomaly_eval:{event_type}:{int(now)}",
                    effective=False,
                    ops_dir=self._ops_dir,
                )
                return None
            message = (
                f"Anomaly detected for {event_type!r} in adaptive mode: "
                f"count={count}, mean={mean:.2f}, std={std:.2f}, "
                f"z={z:.2f} >= threshold={self.adaptive_z_threshold:.2f} "
                f"over {self.window_seconds:.1f}s"
            )

        self._cooldowns[event_type] = now + self.cooldown_seconds
        _emit_rsi_decision_effect(
            activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:AdaptiveAnomalyDetector.observe",
            before=f"mode={active_mode}:count={count}",
            after=f"anomaly_detected:{event_type}:score={score:.2f}",
            receipt_id=f"anomaly:{event_type}:{int(now)}",
            effective=True,
            ops_dir=self._ops_dir,
        )
        return AnomalyEvent(
            event_type=event_type,
            count=count,
            window_s=self.window_seconds,
            baseline_mode=active_mode,
            score=score,
            threshold=threshold,
            timestamp=now,
            message=message,
        )

    def status(self) -> dict[str, Any]:
        now = float(self._clock())
        raw_elapsed = now - self._started_at
        elapsed_s = raw_elapsed if math.isfinite(raw_elapsed) else 0.0
        return {
            "mode": self._mode_at(now),
            "sample_count": self._sample_count,
            "warmup_complete": self._sample_count >= self.warmup_min_samples,
            "elapsed_s": elapsed_s,
            "warmup_min_samples": self.warmup_min_samples,
            "warmup_min_seconds": self.warmup_min_seconds,
            "min_count_floor": self.min_count_floor,
            "active_cooldowns": {
                k: round(v - now, 6)
                for k, v in self._cooldowns.items()
                if math.isfinite(v) and math.isfinite(now) and v > now
            },
            "tracked_event_types": sorted(
                set(self._windows.keys()) | set(self._baseline.keys())
            ),
        }


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows junction/reparse point."""
    if path.is_symlink():
        return True
    if hasattr(os.path, "isjunction") and os.path.isjunction(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


class ProposalSynthesizer:
    """Writes strictly advisory RSI proposal JSON files inside .ops/rsi_proposals/."""

    def __init__(
        self,
        repo_root: str | Path,
        ops_dir: str | Path | None = None,
        *,
        ttl_seconds: float = 86400.0,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._explicit_ops_dir: bool = ops_dir is not None
        self.ops_dir: Path = (
            Path(ops_dir) if ops_dir is not None else (self.repo_root / ".ops")
        )
        self.proposals_dir = self.ops_dir / "rsi_proposals"
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl < 0:
            raise ValueError("ttl_seconds must be finite and >= 0")
        self.ttl_seconds = ttl

    def _resolve_and_verify_proposals_dir(self, *, create: bool) -> Path:
        for comp in (self.ops_dir, self.proposals_dir):
            if _is_symlink_or_junction(comp):
                raise ValueError(
                    f"Refusing to use symlink/junction proposals path: {comp}"
                )

        if create:
            self.proposals_dir.mkdir(parents=True, exist_ok=True)
        elif not self.proposals_dir.exists():
            return self.proposals_dir

        for comp in (self.ops_dir, self.proposals_dir):
            if _is_symlink_or_junction(comp):
                raise ValueError(
                    f"Refusing to use symlink/junction proposals path: {comp}"
                )

        ops_root = self.ops_dir.resolve()
        proposals_root = self.proposals_dir.resolve()
        expected = (ops_root / "rsi_proposals").resolve()
        if (
            not proposals_root.is_relative_to(ops_root)
            or proposals_root != expected
            or (
                not self._explicit_ops_dir
                and not proposals_root.is_relative_to(self.repo_root)
            )
        ):
            raise ValueError(
                f"Proposals directory {proposals_root} escapes expected path {expected}"
            )
        return proposals_root

    def _find_active_dedup(
        self,
        proposals_root: Path,
        dedup_key: str,
        now: float,
    ) -> Path | None:
        if not proposals_root.exists():
            return None
        for entry in proposals_root.iterdir():
            if entry.name.startswith(".") or not entry.name.endswith(".json"):
                continue
            if _is_symlink_or_junction(entry):
                continue
            try:
                resolved = entry.resolve()
                if resolved.parent != proposals_root or not resolved.is_relative_to(
                    proposals_root
                ):
                    continue
                if not resolved.is_file():
                    continue
                data = json.loads(resolved.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                if data.get("dedup_key") != dedup_key:
                    continue
                expires_at = data.get("expires_at")
                if expires_at is None:
                    return resolved
                exp_f = float(expires_at)
                if math.isfinite(exp_f) and exp_f > now:
                    return resolved
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        return None

    def synthesize(
        self,
        symbol: str,
        anomaly: AnomalyEvent | dict[str, Any],
        *,
        recommendation: str = "",
        reason: str = "",
        ttl_seconds: float | None = None,
        dedup_key: str | None = None,
        provenance: dict[str, Any] | None = None,
        smartscript_gate: dict[str, Any] | None = None,
    ) -> Path:
        validate_identifier(symbol)

        if isinstance(anomaly, AnomalyEvent):
            anomaly_data = anomaly.to_dict()
        elif isinstance(anomaly, dict):
            anomaly_data = dict(anomaly)
        else:
            raise ValueError(
                f"anomaly must be AnomalyEvent or dict, got {type(anomaly).__name__}"
            )

        proposals_root = self._resolve_and_verify_proposals_dir(create=True)
        now = time.time()
        effective_ttl = float(self.ttl_seconds if ttl_seconds is None else ttl_seconds)
        if not math.isfinite(effective_ttl) or effective_ttl < 0:
            raise ValueError("ttl_seconds must be finite and >= 0")

        effective_reason = str(reason).strip() or str(anomaly_data.get("message", "")).strip() or (
            f"anomaly_detected:{anomaly_data.get('event_type', 'unknown')}"
        )
        effective_gate = (
            dict(smartscript_gate)
            if isinstance(smartscript_gate, dict)
            else build_smartscript_3gear_gate(
                s0_invariant=f"validate_proposal_schema:{symbol}",
            )
        )
        effective_provenance: dict[str, Any] = {
            "source_organ": _ORGAN_ID,
            "symbol": symbol,
            "event_type": str(anomaly_data.get("event_type", "unknown")),
            "baseline_mode": str(anomaly_data.get("baseline_mode", "unknown")),
            **(dict(provenance) if isinstance(provenance, dict) else {}),
        }

        if dedup_key is None:
            raw_key = "|".join(
                (
                    symbol,
                    str(anomaly_data.get("event_type", "")),
                    str(anomaly_data.get("baseline_mode", "")),
                    str(recommendation),
                )
            )
            effective_dedup_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        else:
            effective_dedup_key = str(dedup_key)

        existing = self._find_active_dedup(proposals_root, effective_dedup_key, now)
        if existing is not None:
            _emit_rsi_decision_effect(
                activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:ProposalSynthesizer.synthesize",
                before=f"symbol={symbol}:dedup_check",
                after=f"proposal_dedup:{existing.name}",
                receipt_id=f"proposal_dedup:{symbol}:{effective_dedup_key[:12]}",
                effective=False,
                ops_dir=self.ops_dir,
            )
            return existing

        filename = f"{symbol}_{int(now * 1000)}_{uuid.uuid4().hex[:8]}.json"
        target_path = (proposals_root / filename).resolve()
        if target_path.parent != proposals_root or not target_path.is_relative_to(
            proposals_root
        ):
            raise ValueError(f"Refusing to write proposal outside {proposals_root}")

        expires_at = now + effective_ttl
        if not math.isfinite(expires_at):
            raise ValueError("expires_at must be finite")
        payload: dict[str, Any] = {
            "advisory_only": True,
            "auto_commit": False,
            "symbol": symbol,
            "reason": effective_reason,
            "created_at": now,
            "ttl_seconds": effective_ttl,
            "expires_at": expires_at,
            "dedup_key": effective_dedup_key,
            "provenance": effective_provenance,
            "smartscript_gate": effective_gate,
            "anomaly": anomaly_data,
            "recommendation": str(recommendation),
        }

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=proposals_root,
                delete=False,
            ) as f:
                tmp_path = f.name
                json.dump(payload, f, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target_path)
        except Exception:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

        _emit_rsi_decision_effect(
            activation_mechanism="fractalpus/rsi/anomaly_and_synthesis.py:ProposalSynthesizer.synthesize",
            before=f"symbol={symbol}:new_proposal",
            after=f"proposal_written:{target_path.name}",
            receipt_id=f"proposal:{symbol}:{effective_dedup_key[:12]}",
            effective=True,
            ops_dir=self.ops_dir,
        )
        return target_path

    def list_proposals(self, *, include_expired: bool = False) -> list[dict[str, Any]]:
        if (
            not self.proposals_dir.exists()
            and not _is_symlink_or_junction(self.proposals_dir)
            and not _is_symlink_or_junction(self.ops_dir)
        ):
            return []

        proposals_root = self._resolve_and_verify_proposals_dir(create=False)
        if not proposals_root.exists():
            return []

        now = time.time()
        items: list[tuple[float, dict[str, Any]]] = []
        for entry in proposals_root.iterdir():
            if entry.name.startswith(".") or not entry.name.endswith(".json"):
                continue
            if _is_symlink_or_junction(entry):
                continue
            try:
                resolved = entry.resolve()
                if resolved.parent != proposals_root or not resolved.is_relative_to(
                    proposals_root
                ):
                    continue
                if not resolved.is_file():
                    continue
                data = json.loads(resolved.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                if not include_expired:
                    expires_at = data.get("expires_at")
                    if expires_at is not None:
                        exp_f = float(expires_at)
                        if not math.isfinite(exp_f) or exp_f <= now:
                            continue
                raw_created = float(data.get("created_at", resolved.stat().st_mtime))
                sort_key = raw_created if math.isfinite(raw_created) else 0.0
                items.append((sort_key, data))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue

        items.sort(key=lambda pair: pair[0], reverse=True)
        return [data for _, data in items]

    def prune_expired(self, *, now: float | None = None) -> int:
        if (
            not self.proposals_dir.exists()
            and not _is_symlink_or_junction(self.proposals_dir)
            and not _is_symlink_or_junction(self.ops_dir)
        ):
            return 0

        proposals_root = self._resolve_and_verify_proposals_dir(create=False)
        if not proposals_root.exists():
            return 0

        cutoff = time.time() if now is None else float(now)
        if not math.isfinite(cutoff):
            raise ValueError("now must be finite")
        removed = 0
        for entry in list(proposals_root.iterdir()):
            if entry.name.startswith(".") or not entry.name.endswith(".json"):
                continue
            if _is_symlink_or_junction(entry):
                continue
            try:
                resolved = entry.resolve()
                if resolved.parent != proposals_root or not resolved.is_relative_to(
                    proposals_root
                ):
                    continue
                if not resolved.is_file():
                    continue
                data = json.loads(resolved.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                expires_at = data.get("expires_at")
                if expires_at is not None:
                    exp_f = float(expires_at)
                    if math.isfinite(exp_f) and exp_f <= cutoff:
                        resolved.unlink()
                        removed += 1
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        return removed

    def build_synthesis_receipt(
        self,
        symbol: str,
        anomaly: AnomalyEvent | dict[str, Any],
        *,
        recommendation: str = "",
        reason: str = "",
        dedup_key: str | None = None,
        provenance: dict[str, Any] | None = None,
        smartscript_gate: dict[str, Any] | None = None,
        severity: str | None = None,
        verified_utc: str | None = None,
    ) -> Any:
        """Build a deterministic SHA-384 receipt via ``anomaly_synthesis_verifier``."""
        from fractalpus.rsi.anomaly_synthesis_verifier import (
            build_synthesis_receipt as _build_receipt,
        )

        return _build_receipt(
            symbol,
            anomaly,
            recommendation=recommendation,
            reason=reason,
            dedup_key=dedup_key,
            provenance=provenance,
            smartscript_gate=smartscript_gate,
            severity=severity,
            verified_utc=verified_utc,
        )

    def verify_proposal_determinism(self, runs: list[Any] | tuple[Any, ...]) -> Any:
        """Verify 2+ synthesis runs are deterministic via ``anomaly_synthesis_verifier``."""
        from fractalpus.rsi.anomaly_synthesis_verifier import (
            verify_synthesis_determinism as _verify_determinism,
        )

        return _verify_determinism(runs)
