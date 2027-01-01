"""Ledger and ops-directory ingestion mixin for ContextualThompsonBandit."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.routing.bandit_cells.ledger import (
    _event_key,
    _is_verified_outcome_row,
    _load_budget_actuals,
    _resolve_verified_pass_at_1,
    _safe_float,
    measured_cost,
    tier_outcome_rows,
)
from fractalpus.routing.bandit_cells.models import (
    BanditObservation,
    normalize_complexity_bucket,
)
from fractalpus.routing.bandit_cells.thompson_io_helpers import (
    _resolve_row_gear,
    parse_routing_ledger_obs,
    parse_tier_outcome_obs,
)


def _read_jsonl_with_stats(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read UTF-8/UTF-8-SIG JSONL dict rows, skipping malformed lines and counting them."""
    if not path.is_file():
        return [], 0
    rows: list[dict[str, Any]] = []
    invalid_lines_skipped = 0
    text = path.read_text(encoding="utf-8-sig")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            invalid_lines_skipped += 1
            continue
        if not isinstance(obj, dict):
            invalid_lines_skipped += 1
            continue
        rows.append(obj)
    return rows, invalid_lines_skipped


def rebuild_thompson_state_from_ledger(
    ledger_path: str | Path,
    state_path: str | Path,
    *,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
) -> dict[str, Any]:
    """Rebuild ``thompson_state.json`` atomically from a ``routing_ledger.jsonl`` file."""
    l_path = Path(ledger_path)
    s_path = Path(state_path)
    rows, invalid_lines_skipped = _read_jsonl_with_stats(l_path)
    arms: dict[str, dict[str, Any]] = {}
    outcome_samples = 0

    for row in rows:
        role = str(row.get("role") or row.get("role_id") or "default").strip().lower() or "default"
        gear = str(
            row.get("gear")
            or row.get("selected_gear")
            or row.get("active_gear")
            or row.get("tier")
            or "cruise"
        ).strip().lower() or "cruise"
        task_family = str(
            row.get("task_family") or row.get("complexity_bucket") or "general"
        ).strip().lower() or "general"
        arm_key = f"{role}|{gear}|{task_family}"
        entry = arms.setdefault(
            arm_key,
            {
                "alpha": float(prior_alpha),
                "beta": float(prior_beta),
                "n_observations": 0,
                "model": str(row.get("model") or row.get("selected_model") or "").strip(),
            },
        )
        if not entry["model"]:
            candidate_model = str(row.get("model") or row.get("selected_model") or "").strip()
            if candidate_model:
                entry["model"] = candidate_model
        pass_at_1 = _resolve_verified_pass_at_1(
            row,
            fallback_keys=("passed", "pass_at_1", "first_pass_ci", "verified_pass", "outcome"),
        )
        if pass_at_1 is not None:
            outcome_samples += 1
            entry["n_observations"] += 1
            if pass_at_1:
                entry["alpha"] += 1.0
            else:
                entry["beta"] += 1.0

    state: dict[str, Any] = {
        "schema_version": "1.0",
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "source_ledger": str(l_path.name),
        "total_ledger_rows": len(rows) + invalid_lines_skipped,
        "valid_lines": len(rows),
        "sample_count": len(rows),
        "outcome_samples": outcome_samples,
        "invalid_lines_skipped": invalid_lines_skipped,
        "arms": arms,
    }
    atomic_write_json(s_path, state)
    return state


class ThompsonIOMixin:
    """Ingestion methods for routing ledgers and ``.ops`` outcome directories."""

    def _read_ledger(self, path: Path) -> list[dict[str, Any]]:
        try:
            rows, skipped = _read_jsonl_with_stats(path)
            self.invalid_lines_skipped = int(getattr(self, "invalid_lines_skipped", 0)) + skipped
            return rows
        except (OSError, UnicodeError) as exc:
            self.read_errors.append(exc)
            return []

    def persist_thompson_state(self, state_path: str | Path | None = None) -> dict[str, Any] | None:
        """Persist current bandit posteriors atomically as BOM-less UTF-8 JSON (fail-open)."""
        target: Path | None
        if state_path is not None:
            target = Path(state_path)
        elif getattr(self, "_ops_dir", None) is not None:
            target = Path(self._ops_dir) / "routing" / "thompson_state.json"
        else:
            return None
        arms: dict[str, dict[str, Any]] = {}
        posteriors = getattr(self, "_posteriors", {})
        for ctx_key, gear_map in posteriors.items():
            role = getattr(ctx_key, "role", "default") or "default"
            task_family = getattr(ctx_key, "complexity_bucket", "general") or "general"
            for gear, post in gear_map.items():
                arm_key = f"{role}|{gear}|{task_family}"
                existing = arms.get(arm_key)
                obs_n = int(getattr(post, "observations", 0))
                if existing is None or obs_n >= int(existing.get("n_observations", 0)):
                    arms[arm_key] = {
                        "alpha": float(getattr(post, "alpha", getattr(self, "prior_alpha", 1.0))),
                        "beta": float(getattr(post, "beta", getattr(self, "prior_beta", 1.0))),
                        "n_observations": obs_n,
                        "model": "",
                    }
        state: dict[str, Any] = {
            "schema_version": "1.0",
            "updated_utc": datetime.now(timezone.utc).isoformat(),
            "sample_count": int(getattr(self, "_total_observations", 0)),
            "routing_ledger_samples": int(getattr(self, "routing_ledger_samples", 0)),
            "invalid_lines_skipped": int(getattr(self, "invalid_lines_skipped", 0)),
            "arms": arms,
        }
        try:
            atomic_write_json(target, state)
        except OSError:
            return None
        return state

    def _apply_ledger_observations(
        self,
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None],
        unkeyed_obs: dict[str, BanditObservation],
        *,
        ledger_source: str,
        higher_priority_sources: frozenset[str] = frozenset(),
    ) -> int:
        ingested = 0
        needs_rebuild = False
        for conv_id, maybe_obs in latest_obs_or_none_by_conv.items():
            existing_src = self._ingested_conv_source.get(conv_id)
            if existing_src and existing_src in higher_priority_sources:
                continue
            prev_obs = self._ingested_conv_obs.get(conv_id)
            if maybe_obs is not None and maybe_obs.cost_usd is None and prev_obs is not None:
                maybe_obs = replace(maybe_obs, cost_usd=prev_obs.cost_usd)
            self._set_conversation_outcome(conv_id, ledger_source, maybe_obs)
            if maybe_obs is None:
                if prev_obs is not None:
                    needs_rebuild = True
                continue
            if prev_obs is not None:
                if self._obs_equal(prev_obs, maybe_obs):
                    continue
                needs_rebuild = True
            elif not needs_rebuild:
                self._apply_observation_to_posteriors(maybe_obs)
            ingested += 1
        if needs_rebuild:
            self._rebuild_posteriors()
        for key, obs in unkeyed_obs.items():
            identity = (ledger_source, key)
            if identity in self._seen_events:
                continue
            self._seen_events.add(identity)
            self.observe(obs)
            if ledger_source == "routing_ledger":
                self.routing_ledger_samples += 1
            ingested += 1
        return ingested

    def ingest_routing_ledger(
        self,
        ledger_path: str | Path,
        *,
        budget_actuals: Mapping[str, float] | None = None,
        require_verified: bool = True,
    ) -> int:
        """Ingest outcome-bearing receipts from a ``routing_ledger.jsonl`` file."""
        latest_gear_by_conv: dict[str, str] = {}
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None] = {}
        unkeyed_obs: dict[str, BanditObservation] = {}
        for row in self._read_ledger(Path(ledger_path)):
            pass_at_1 = _resolve_verified_pass_at_1(
                row,
                fallback_keys=("passed", "pass_at_1", "first_pass_ci", "verified_pass", "outcome"),
            )
            if pass_at_1 is None:
                continue
            if require_verified and (row.get("retirement_only") is True or not _is_verified_outcome_row(row)):
                self.quarantined_unverified_rows += 1
                continue
            conv_id_raw = str(row.get("conversation_id") or "").strip()
            gear = _resolve_row_gear(
                row.get("gear") or row.get("selected_gear") or row.get("active_gear") or "",
                conv_id_raw,
                latest_gear_by_conv,
                latest_obs_or_none_by_conv,
                self.default_gears,
            )
            if gear is None:
                continue
            obs = parse_routing_ledger_obs(
                row,
                gear=gear,
                pass_at_1=pass_at_1,
                conv_id_raw=conv_id_raw,
                prev_obs=latest_obs_or_none_by_conv.get(conv_id_raw),
                budget_actuals=budget_actuals,
            )
            if conv_id_raw:
                latest_obs_or_none_by_conv[conv_id_raw] = obs
            else:
                unkeyed_obs[_event_key(row)] = obs
        ingested = self._apply_ledger_observations(
            latest_obs_or_none_by_conv,
            unkeyed_obs,
            ledger_source="routing_ledger",
            higher_priority_sources=frozenset(
                {"tier_outcomes", "specialization_role_outcomes", "role_outcomes"}
            ),
        )
        if getattr(self, "_ops_dir", None) is not None:
            self.persist_thompson_state()
        return ingested

    def ingest_ops_dir(
        self,
        ops_dir: str | Path,
        *,
        require_verified: bool = True,
        unwritten: Sequence[dict[str, Any]] = (),
    ) -> int:
        """Ingest verified outcomes from an ``.ops`` directory."""
        root = Path(ops_dir)
        if not root.is_dir():
            return 0
        budget_actuals = _load_budget_actuals(root / "budget_ledger.db")
        ingested = 0
        verified_tier_by_conv: dict[str, dict[str, Any]] = {}
        unkeyed_tier_obs: dict[str, BanditObservation] = {}

        # 1. .ops/tier_outcomes.jsonl
        latest_gear_by_conv: dict[str, str] = {}
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None] = {}
        try:
            tier_rows, self.pending_tier_outcomes = tier_outcome_rows(root, unwritten)
        except (OSError, UnicodeError) as exc:
            self.read_errors.append(exc)
            return 0
        for row in tier_rows:
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            if conv_id:
                verified_tier_by_conv[conv_id] = row
            gear = _resolve_row_gear(
                row.get("active_gear") or row.get("gear") or "",
                conv_id,
                latest_gear_by_conv,
                latest_obs_or_none_by_conv,
                self.default_gears,
            )
            if gear is None:
                continue
            obs = parse_tier_outcome_obs(
                row,
                gear=gear,
                conv_id=conv_id,
                prev_obs=latest_obs_or_none_by_conv.get(conv_id),
                budget_actuals=budget_actuals,
            )
            if obs is None:
                continue
            if conv_id:
                latest_obs_or_none_by_conv[conv_id] = obs
            else:
                unkeyed_tier_obs[_event_key(row)] = obs
        ingested += self._apply_ledger_observations(
            latest_obs_or_none_by_conv, unkeyed_tier_obs, ledger_source="tier_outcomes",
        )

        # 2. .ops/specialization/role_outcomes.jsonl
        spec_latest_gear: dict[str, str] = {}
        spec_latest_obs: dict[str, BanditObservation | None] = {}
        spec_unkeyed: dict[str, BanditObservation] = {}
        for row in self._read_ledger(root / "specialization" / "role_outcomes.jsonl"):
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            linked = verified_tier_by_conv.get(conv_id) if conv_id else None
            raw_gear = row.get("active_gear") or row.get("gear") or (linked.get("active_gear") if linked else "") or ""
            gear = _resolve_row_gear(raw_gear, conv_id, spec_latest_gear, spec_latest_obs, self.default_gears)
            if gear is None:
                continue
            pass_val = _resolve_verified_pass_at_1(
                row, fallback_keys=("verified_pass", "first_pass_merge", "ci_passed"),
            )
            if pass_val is None:
                continue
            cost_usd = measured_cost(row, spec_latest_obs.get(conv_id))
            if cost_usd is None and linked is not None:
                cost_usd = measured_cost(linked)
            latency_s = _safe_float(row.get("latency_sec") or row.get("latency_s"))
            if latency_s is None and linked is not None:
                latency_s = _safe_float(linked.get("wall_seconds"))
            obs = BanditObservation(
                gear=gear,
                level=str(row.get("level") or (linked.get("level") if linked else "worker")),
                role=str(row.get("role_id") or row.get("role") or "worker"),
                complexity_bucket=normalize_complexity_bucket(row.get("complexity_bucket") or row.get("task_family") or gear),
                repo_stack=str(row.get("repo_stack") or "unknown"),
                pass_at_1=bool(pass_val),
                cost_usd=cost_usd,
                latency_s=latency_s,
                source="specialization_role_outcomes",
                conversation_id=conv_id or None,
            )
            if conv_id:
                spec_latest_obs[conv_id] = obs
            else:
                spec_unkeyed[_event_key(row)] = obs
        ingested += self._apply_ledger_observations(
            spec_latest_obs, spec_unkeyed,
            ledger_source="specialization_role_outcomes",
            higher_priority_sources=frozenset({"tier_outcomes"}),
        )

        # 3. .ops/role_outcomes.jsonl
        role_latest_gear: dict[str, str] = {}
        role_latest_obs: dict[str, BanditObservation | None] = {}
        role_unkeyed: dict[str, BanditObservation] = {}
        for row in self._read_ledger(root / "role_outcomes.jsonl"):
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            gear = _resolve_row_gear(
                row.get("gear") or row.get("active_gear") or "",
                conv_id, role_latest_gear, role_latest_obs, self.default_gears,
            )
            if gear is None:
                continue
            pass_val = _resolve_verified_pass_at_1(
                row, fallback_keys=("verified_pass", "pass_at_1", "first_pass_ci", "ci_passed"),
            )
            if pass_val is None:
                continue
            obs = BanditObservation(
                gear=gear,
                level=str(row.get("level") or "worker"),
                role=str(row.get("role") or row.get("role_id") or "worker"),
                complexity_bucket=normalize_complexity_bucket(row.get("complexity_bucket") or row.get("task_family") or gear),
                repo_stack=str(row.get("repo_stack") or "unknown"),
                pass_at_1=bool(pass_val),
                cost_usd=measured_cost(row, role_latest_obs.get(conv_id)),
                latency_s=_safe_float(row.get("wall_seconds") or row.get("latency_sec") or row.get("latency_s")),
                source="role_outcomes",
                conversation_id=conv_id or None,
            )
            if conv_id:
                role_latest_obs[conv_id] = obs
            else:
                role_unkeyed[_event_key(row)] = obs
        ingested += self._apply_ledger_observations(
            role_latest_obs, role_unkeyed,
            ledger_source="role_outcomes",
            higher_priority_sources=frozenset({"tier_outcomes", "specialization_role_outcomes"}),
        )

        # 4. .ops/routing_ledger.jsonl
        ingested += self.ingest_routing_ledger(
            root / "routing_ledger.jsonl", budget_actuals=budget_actuals, require_verified=require_verified,
        )
        return ingested

    @classmethod
    def from_ops_dir(
        cls,
        ops_dir: str | Path,
        *,
        require_verified: bool = True,
        **kwargs: Any,
    ) -> ThompsonIOMixin:
        bandit = cls(ops_dir=ops_dir, **kwargs)
        bandit.ingest_ops_dir(ops_dir, require_verified=require_verified)
        return bandit
