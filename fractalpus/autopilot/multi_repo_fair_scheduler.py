"""Deficit round-robin and wait-age weighted fair-share wave scheduler for MultiRepoAutopilotHub.

Schedules across an unbounded number of enrolled repositories without starvation,
governed strictly by live resource backpressure (``retry_after_s``,
``rate_limit_429_count``, ``ram_backpressure``, and ``pacing_multiplier``).
Zero invented concurrency or repository caps.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json


def _finite_non_negative(value: Any, default: float = 0.0) -> float:
    """Coerce ``value`` to a finite non-negative float, falling back to ``default``."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0.0:
        return default
    return parsed


def _finite_positive(value: Any, default: float = 1.0) -> float:
    """Coerce ``value`` to a finite positive float, falling back to ``default``."""
    parsed = _finite_non_negative(value, default=default)
    return parsed if parsed > 0.0 else default


@dataclass
class RepoFairShareState:
    """Per-repository fair-share accounting state."""

    repo_key: str
    weight: float = 1.0
    deficit: float = 0.0
    last_served_monotonic: float = 0.0
    served_count: int = 0
    retry_after_s: float = 0.0
    rate_limit_429_count: int = 0
    ram_backpressure: bool = False
    pacing_multiplier: float = 1.0
    consecutive_skips: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RepoFairShareState:
        repo_key = str(data.get("repo_key") or "").strip()
        return cls(
            repo_key=repo_key,
            weight=_finite_positive(data.get("weight"), 1.0),
            deficit=float(data.get("deficit") or 0.0) if math.isfinite(float(data.get("deficit") or 0.0)) else 0.0,
            last_served_monotonic=_finite_non_negative(data.get("last_served_monotonic"), 0.0),
            served_count=max(0, int(data.get("served_count") or 0)),
            retry_after_s=_finite_non_negative(data.get("retry_after_s"), 0.0),
            rate_limit_429_count=max(0, int(data.get("rate_limit_429_count") or 0)),
            ram_backpressure=bool(data.get("ram_backpressure", False)),
            pacing_multiplier=_finite_positive(data.get("pacing_multiplier"), 1.0),
            consecutive_skips=max(0, int(data.get("consecutive_skips") or 0)),
        )


@dataclass(frozen=True)
class FairShareDecision:
    """Compact scheduling snapshot returned for a repository wave slot."""

    repo_key: str
    rank: int
    score: float
    deficit: float
    wait_age_s: float
    weight: float
    backpressure_penalty: float
    retry_after_s: float
    rate_limit_429_count: int
    ram_backpressure: bool
    pacing_multiplier: float

    def to_receipt_fields(self) -> dict[str, Any]:
        return {
            "fair_share_rank": self.rank,
            "fair_share_score": round(self.score, 4),
            "fair_share_deficit": round(self.deficit, 4),
            "fair_share_wait_age_s": round(self.wait_age_s, 3),
            "fair_share_backpressure_penalty": round(self.backpressure_penalty, 4),
        }


class MultiRepoFairScheduler:
    """Deficit round-robin + wait-age weighted fair-share scheduler across repos.

    Repositories accrue deficit proportional to ``weight * base_quantum`` on each
    ordering wave and pay ``1.0 * pacing_multiplier`` when served. Live backpressure
    (``retry_after_s``, ``rate_limit_429_count``, ``ram_backpressure``,
    ``pacing_multiplier``) penalizes a repository's effective priority without
    imposing any artificial cap on the number of enrolled repositories or workers.
    """

    def __init__(
        self,
        *,
        base_quantum: float = 1.0,
        wait_age_boost: float = 0.25,
        state_path: Path | str | None = None,
    ) -> None:
        self.base_quantum = _finite_positive(base_quantum, 1.0)
        self.wait_age_boost = _finite_non_negative(wait_age_boost, 0.25)
        self.state_path = Path(state_path).expanduser().resolve() if state_path is not None else None
        self._states: dict[str, RepoFairShareState] = {}
        self._last_decisions: dict[str, FairShareDecision] = {}
        if self.state_path is not None and self.state_path.is_file():
            self.load_state(self.state_path)

    def _get_or_create(self, repo_key: str, *, weight: float | None = None) -> RepoFairShareState:
        state = self._states.get(repo_key)
        if state is None:
            state = RepoFairShareState(
                repo_key=repo_key,
                weight=_finite_positive(weight, 1.0) if weight is not None else 1.0,
            )
            self._states[repo_key] = state
        elif weight is not None and weight > 0.0:
            state.weight = _finite_positive(weight, state.weight)
        return state

    def prune_unenrolled(self, active_keys: Iterable[str]) -> list[str]:
        """Remove fair-share state for any repository key not in ``active_keys``."""
        active = {str(k) for k in active_keys}
        pruned: list[str] = []
        for key in list(self._states.keys()):
            if key not in active:
                self._states.pop(key, None)
                self._last_decisions.pop(key, None)
                pruned.append(key)
        return pruned

    def _backpressure_penalty(self, state: RepoFairShareState) -> float:
        penalty = 0.0
        if state.retry_after_s > 0.0:
            penalty += state.retry_after_s
        if state.rate_limit_429_count > 0:
            penalty += float(state.rate_limit_429_count) * 2.0
        if state.ram_backpressure:
            penalty += 1.5
        if state.pacing_multiplier > 1.0:
            penalty += (state.pacing_multiplier - 1.0) * 1.0
        return penalty

    def order_repos(
        self,
        repos: Sequence[Mapping[str, Any]],
        *,
        key_fn: Any | None = None,
        now: float | None = None,
    ) -> list[Mapping[str, Any]]:
        """Order repositories by fair-share score (highest priority first).

        Updates per-repo deficit and records compact ``FairShareDecision`` snapshots
        accessible via ``get_decision(repo_key)``.
        """
        current_now = time.monotonic() if now is None else _finite_non_negative(now, time.monotonic())
        scored: list[tuple[float, float, str, Mapping[str, Any], RepoFairShareState, float, float]] = []

        for entry in repos:
            raw_repo = entry.get("repo_dir")
            if not raw_repo:
                continue
            repo_key = str(key_fn(raw_repo)) if key_fn is not None else str(raw_repo)
            weight = _finite_positive(entry.get("weight", entry.get("priority_weight", 1.0)), 1.0)
            state = self._get_or_create(repo_key, weight=weight)
            # Accrue fair-share deficit for this wave
            state.deficit += state.weight * self.base_quantum
            wait_age_s = (
                max(0.0, current_now - state.last_served_monotonic)
                if state.last_served_monotonic > 0.0
                else (current_now if current_now > 0.0 else 1.0)
            )
            penalty = self._backpressure_penalty(state)
            score = state.deficit + (wait_age_s * self.wait_age_boost) - penalty
            scored.append((score, state.last_served_monotonic, repo_key, entry, state, wait_age_s, penalty))

        # Sort by highest score first, then oldest last_served_monotonic, then key for determinism.
        scored.sort(key=lambda item: (-item[0], item[1], item[2]))

        ordered: list[Mapping[str, Any]] = []
        self._last_decisions.clear()
        for rank, (score, _last_served, repo_key, entry, state, wait_age_s, penalty) in enumerate(scored):
            ordered.append(entry)
            self._last_decisions[repo_key] = FairShareDecision(
                repo_key=repo_key,
                rank=rank,
                score=score,
                deficit=state.deficit,
                wait_age_s=wait_age_s,
                weight=state.weight,
                backpressure_penalty=penalty,
                retry_after_s=state.retry_after_s,
                rate_limit_429_count=state.rate_limit_429_count,
                ram_backpressure=state.ram_backpressure,
                pacing_multiplier=state.pacing_multiplier,
            )
        return ordered

    def record_served(
        self,
        repo_key: str,
        *,
        now: float | None = None,
        retry_after_s: float = 0.0,
        rate_limit_429_count: int = 0,
        ram_backpressure: bool = False,
        pacing_multiplier: float = 1.0,
        cost: float = 1.0,
    ) -> FairShareDecision:
        """Record that ``repo_key`` was served and update its live backpressure signals."""
        current_now = time.monotonic() if now is None else _finite_non_negative(now, time.monotonic())
        state = self._get_or_create(str(repo_key))
        pacing = _finite_positive(pacing_multiplier, 1.0)
        effective_cost = _finite_positive(cost, 1.0) * pacing
        state.deficit -= effective_cost
        state.last_served_monotonic = current_now
        state.served_count += 1
        state.retry_after_s = _finite_non_negative(retry_after_s, 0.0)
        state.rate_limit_429_count = max(0, int(rate_limit_429_count))
        state.ram_backpressure = bool(ram_backpressure)
        state.pacing_multiplier = pacing
        state.consecutive_skips = 0

        existing = self._last_decisions.get(str(repo_key))
        penalty = self._backpressure_penalty(state)
        decision = FairShareDecision(
            repo_key=str(repo_key),
            rank=existing.rank if existing is not None else 0,
            score=existing.score if existing is not None else (state.deficit - penalty),
            deficit=state.deficit,
            wait_age_s=existing.wait_age_s if existing is not None else 0.0,
            weight=state.weight,
            backpressure_penalty=penalty,
            retry_after_s=state.retry_after_s,
            rate_limit_429_count=state.rate_limit_429_count,
            ram_backpressure=state.ram_backpressure,
            pacing_multiplier=state.pacing_multiplier,
        )
        self._last_decisions[str(repo_key)] = decision
        if self.state_path is not None:
            self.save_state(self.state_path)
        return decision

    def get_decision(self, repo_key: str) -> FairShareDecision | None:
        """Return the latest ``FairShareDecision`` recorded for ``repo_key``."""
        return self._last_decisions.get(str(repo_key))

    def get_state(self, repo_key: str) -> RepoFairShareState | None:
        """Return the current ``RepoFairShareState`` for ``repo_key``."""
        return self._states.get(str(repo_key))

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of all fair-share states."""
        return {
            "schema_version": 1,
            "base_quantum": self.base_quantum,
            "wait_age_boost": self.wait_age_boost,
            "repos": {key: st.to_dict() for key, st in sorted(self._states.items())},
        }

    def save_state(self, path: Path | str | None = None) -> Path:
        """Atomically persist fair-share state via ``fractalpus.fs_atomic``."""
        target = Path(path).expanduser().resolve() if path is not None else self.state_path
        if target is None:
            raise ValueError("state_path must be provided to save fair-share state")
        atomic_write_json(target, self.snapshot())
        return target

    def load_state(self, path: Path | str | None = None) -> int:
        """Load persisted fair-share state from disk. Returns number of repos loaded."""
        target = Path(path).expanduser().resolve() if path is not None else self.state_path
        if target is None or not target.is_file():
            return 0
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return 0
        if not isinstance(raw, Mapping):
            return 0
        repos_map = raw.get("repos")
        if not isinstance(repos_map, Mapping):
            return 0
        loaded = 0
        for key, item in repos_map.items():
            if not isinstance(item, Mapping):
                continue
            state = RepoFairShareState.from_dict({**item, "repo_key": item.get("repo_key") or key})
            if state.repo_key:
                self._states[state.repo_key] = state
                loaded += 1
        return loaded
