"""Selection, Pareto pruning, and pre-dispatch telemetry mixin."""

from __future__ import annotations

import random
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.jev_features import (
    RoutingFeatureVectorV1,
    extract_routing_feature_vector,
)
from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
    normalize_complexity_bucket,
)
from fractalpus.routing.bandit_cells.ledger import _clamp_unit_float
from fractalpus.routing.bandit_cells.models import (
    BanditContextKey,
    BanditSelection,
    GearPosterior,
    _norm_token,
)


class ThompsonSelectMixin:
    """Thompson Sampling selection, Pareto dominance pruning, and route recording."""

    def _candidate_gears(
        self,
        *,
        min_gear: str,
        max_gear: str,
        gear_order: Sequence[str] | None,
    ) -> list[str]:
        order = tuple(str(g).strip().lower() for g in (gear_order or self.default_gears))
        lo_raw = str(min_gear or order[0]).strip().lower()
        hi_raw = str(max_gear or order[-1]).strip().lower()
        lo_idx = order.index(lo_raw) if lo_raw in order else 0
        hi_idx = order.index(hi_raw) if hi_raw in order else len(order) - 1
        if lo_idx > hi_idx:
            lo_idx, hi_idx = hi_idx, lo_idx
        return list(order[lo_idx : hi_idx + 1])

    def _est_cost_latency(self, post: GearPosterior) -> tuple[float, float]:
        prior_cost, prior_lat = self._gear_prior(post.gear)
        est_cost = post.mean_cost_usd if post.cost_count > 0 else prior_cost
        est_lat = post.mean_latency_s if post.latency_count > 0 else prior_lat
        return est_cost, est_lat

    def _pareto_prune(
        self,
        candidates: list[str],
        posteriors: dict[str, GearPosterior],
    ) -> tuple[list[str], list[str]]:
        dominated: set[str] = set()
        for a in candidates:
            pa = posteriors[a]
            if pa.observations < self.min_obs_for_dominance:
                continue
            cost_a, lat_a = self._est_cost_latency(pa)
            pass_a = pa.mean_pass_prob
            for b in candidates:
                if a == b or b in dominated:
                    continue
                pb = posteriors[b]
                if pb.observations < self.min_obs_for_dominance:
                    continue
                cost_b, lat_b = self._est_cost_latency(pb)
                pass_b = pb.mean_pass_prob
                ge_all = pass_a >= pass_b and cost_a <= cost_b and lat_a <= lat_b
                strict = pass_a > pass_b or cost_a < cost_b or lat_a < lat_b
                if ge_all and strict:
                    dominated.add(b)
        frontier = [g for g in candidates if g not in dominated]
        if not frontier:
            frontier = list(candidates)
            dominated.clear()
        return frontier, [g for g in candidates if g in dominated]

    def select(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str,
        repo_stack: str = "unknown",
        epistemic_uncertainty: float | None = None,
        min_gear: str = "eco",
        max_gear: str = "overdrive",
        seed: int | None = None,
        cost_weight: float | None = None,
        latency_weight: float | None = None,
        gear_order: Sequence[str] | None = None,
        cfg: dict[str, Any] | None = None,
        task_spec: Mapping[str, Any] | None = None,
        feature_vector: RoutingFeatureVectorV1 | None = None,
        emit_ledger: bool = True,
    ) -> BanditSelection:
        _ = cfg  # Reserved for future catalog-driven overrides.
        t0 = time.perf_counter()
        clamped_u = _clamp_unit_float(epistemic_uncertainty)
        candidates = self._candidate_gears(
            min_gear=min_gear,
            max_gear=max_gear,
            gear_order=gear_order,
        )
        ctx = BanditContextKey(
            level=_norm_token(level, "*"),
            role=_norm_token(role, "*"),
            complexity_bucket=normalize_complexity_bucket(complexity_bucket),
            repo_stack=_norm_token(repo_stack, "unknown"),
        )

        resolved_key: BanditContextKey = ctx
        resolved_bucket: dict[str, GearPosterior] = {}
        total_obs = 0
        for key in ctx.backoff_chain():
            bucket = self._posteriors.get(key)
            if not bucket:
                continue
            obs_sum = sum(bucket[g].observations for g in candidates if g in bucket)
            if obs_sum >= self.min_obs_for_context:
                resolved_key = key
                resolved_bucket = bucket
                total_obs = obs_sum
                break

        has_empirical = total_obs > 0
        posteriors: dict[str, GearPosterior] = {
            g: resolved_bucket[g]
            if g in resolved_bucket
            else GearPosterior(gear=g, alpha=self.prior_alpha, beta=self.prior_beta)
            for g in candidates
        }

        frontier, dominated = self._pareto_prune(candidates, posteriors)
        cost_w = self.cost_weight if cost_weight is None else float(cost_weight)
        lat_w = self.latency_weight if latency_weight is None else float(latency_weight)
        rng = random.Random(seed)

        best_gear = frontier[0]
        best_utility = -1.0
        best_sampled_p = 0.0
        sampled_by_gear: dict[str, tuple[float, float]] = {}

        for gear in frontier:
            post = posteriors[gear]
            p_hat = rng.betavariate(post.alpha, post.beta)
            est_cost, est_lat = self._est_cost_latency(post)
            denom = (
                cost_w * max(est_cost, self.cost_floor)
                + lat_w * max(est_lat, self.latency_floor)
                + self.utility_floor
            )
            utility = p_hat / denom
            sampled_by_gear[gear] = (p_hat, utility)
            if utility > best_utility:
                best_utility = utility
                best_gear = gear
                best_sampled_p = p_hat

        def _apply_uncertainty_shift(chosen_g: str) -> str:
            if clamped_u is None:
                return chosen_g
            cur_i = candidates.index(chosen_g)
            if clamped_u >= 0.45:
                st = 2 if clamped_u >= 0.75 else 1
                tgt = min(len(candidates) - 1, cur_i + st)
                if (
                    has_empirical
                    and posteriors[chosen_g].mean_pass_prob < 0.60
                    and tgt < len(candidates) - 1
                ):
                    stronger_g = [
                        i
                        for i in range(cur_i + 1, len(candidates))
                        if posteriors[candidates[i]].mean_pass_prob >= 0.60
                    ]
                    if stronger_g:
                        tgt = max(tgt, stronger_g[0])
                return candidates[tgt]
            if clamped_u < 0.30 and has_empirical:
                best_cost_c, _ = self._est_cost_latency(posteriors[chosen_g])
                qual: list[tuple[float, int, str]] = []
                for g_cand in frontier:
                    if g_cand == chosen_g:
                        continue
                    g_i = candidates.index(g_cand)
                    if g_i >= cur_i:
                        continue
                    gp = posteriors[g_cand]
                    if gp.observations >= 2 and gp.mean_pass_prob >= 0.75:
                        g_cost, _ = self._est_cost_latency(gp)
                        if g_cost < best_cost_c:
                            qual.append((g_cost, g_i, g_cand))
                if qual:
                    qual.sort(key=lambda item: (item[0], item[1]))
                    return qual[0][2]
            return chosen_g

        pre_shift_gear = best_gear
        best_gear = _apply_uncertainty_shift(best_gear)
        shifted_for_uncertainty = best_gear != pre_shift_gear

        best_post = posteriors[best_gear]
        best_est_cost, best_est_lat = self._est_cost_latency(best_post)
        if shifted_for_uncertainty:
            if best_gear in sampled_by_gear:
                best_sampled_p, best_utility = sampled_by_gear[best_gear]
            else:
                p_hat = rng.betavariate(best_post.alpha, best_post.beta)
                utility = p_hat / (
                    cost_w * max(best_est_cost, self.cost_floor)
                    + lat_w * max(best_est_lat, self.latency_floor)
                    + self.utility_floor
                )
                best_sampled_p, best_utility = p_hat, utility
                sampled_by_gear[best_gear] = (best_sampled_p, best_utility)

        if feature_vector is not None:
            rfv = feature_vector
        elif isinstance(task_spec, Mapping):
            rfv = extract_routing_feature_vector(dict(task_spec))
        else:
            rfv = extract_routing_feature_vector(
                {
                    "complexity": complexity_bucket,
                    "tier": level,
                    "role": role,
                    "repo_stack": repo_stack,
                }
            )

        # Estimate exact policy propensity pi(a|x) through the same uncertainty shift
        # using an isolated RNG so the action draw above stays unaffected.
        if len(candidates) == 1:
            propensity = 1.0
        else:
            mc_draws = 64
            mc_rng = random.Random(f"propensity|{ctx.as_str()}|{clamped_u}|{rfv.feature_hash()}")
            win_count = 0
            for _ in range(mc_draws):
                draw_best = frontier[0]
                draw_u = -1.0
                for g_mc in frontier:
                    p_mc = posteriors[g_mc]
                    ph_mc = mc_rng.betavariate(p_mc.alpha, p_mc.beta)
                    ec_mc, el_mc = self._est_cost_latency(p_mc)
                    dn_mc = (
                        cost_w * max(ec_mc, self.cost_floor)
                        + lat_w * max(el_mc, self.latency_floor)
                        + self.utility_floor
                    )
                    u_mc = ph_mc / dn_mc
                    if u_mc > draw_u:
                        draw_u = u_mc
                        draw_best = g_mc
                if _apply_uncertainty_shift(draw_best) == best_gear:
                    win_count += 1
            propensity = max(1e-6, min(1.0, round((win_count + 1.0) / (mc_draws + len(candidates)), 6)))

        selection = BanditSelection(
            context_key=ctx.as_str(),
            selected_gear=best_gear,
            posterior_mean=best_post.mean_pass_prob,
            sampled_pass_prob=best_sampled_p,
            sampled_utility=best_utility,
            est_cost_usd=best_est_cost,
            est_latency_s=best_est_lat,
            observations=total_obs,
            has_empirical_evidence=has_empirical,
            pareto_frontier=frontier,
            dominated_gears=dominated,
            gear_posteriors={g: posteriors[g].to_dict() for g in candidates},
            source="thompson_empirical" if has_empirical else "thompson_prior",
            resolved_backoff_key=resolved_key.as_str() if has_empirical else "prior",
            epistemic_uncertainty=clamped_u,
            shifted_for_uncertainty=shifted_for_uncertainty,
            propensity=propensity,
            feature_hash=rfv.feature_hash(),
            feature_vector=rfv.to_dict(),
        )

        elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
        if emit_ledger:
            self._record_route(selection, pre_shift_gear, task_spec, elapsed_ms=elapsed_ms)
        return selection

    def _record_route(
        self,
        selection: BanditSelection,
        pre_shift_gear: str,
        task_spec: Mapping[str, Any] | None,
        *,
        elapsed_ms: float = 0.001,
    ) -> None:
        """Record the pre-dispatch recommendation, before downstream safety clamps."""
        if self._ops_dir is None or not Path(self._ops_dir).is_dir():
            return
        from fractalpus.effective_work import (
            DECISION_CONTRACT_SCHEMA,
            DECISION_EFFECT_SCHEMA,
        )
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        # Both auto-transmission and gear_shifting ignore unshifted prior draws.
        eligible = selection.has_empirical_evidence or selection.shifted_for_uncertainty
        before = pre_shift_gear if selection.shifted_for_uncertainty else None
        after = selection.selected_gear if eligible else None
        spec = task_spec or {}
        provenance = "live_execution"
        if spec.get("dry_run"):
            provenance = "dry_run"
        elif spec.get("synthetic_test") or spec.get("fixture"):
            provenance = "synthetic_test"

        producer_id = "fractalpus.routing.thompson_bandit"
        model_id = str(spec.get("model") or spec.get("selected_model") or "").strip()
        detail: dict[str, Any] = {
            "surface": "bus_pre_dispatch",
            "event": "gear_route_selected",
            "source": selection.source,
            "selected_gear": selection.selected_gear,
            "active_gear": selection.selected_gear,
            "feature_hash": selection.feature_hash,
            "shifted_for_uncertainty": selection.shifted_for_uncertainty,
            "elapsed_ms": elapsed_ms,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
        if model_id:
            detail["model"] = model_id
        record_organ_activation(
            producer_id,
            ops_dir=self._ops_dir,
            phase="bus_pre_dispatch",
            invoked=True,
            effective=eligible,
            provenance=provenance,
            detail=detail,
            decision_contract={
                "schema_version": DECISION_CONTRACT_SCHEMA,
                "producer_id": producer_id,
                "identified_consumer": "fractalpus.auto_transmission.select_transmission_gear_and_model",
                "activation_mechanism": "bus_pre_dispatch",
                "default_on": True,
            },
            decision_effect={
                "schema_version": DECISION_EFFECT_SCHEMA,
                "producer_id": producer_id,
                "behavioral_delta": {"before": before, "after": after, "changed": before != after},
            },
        )

    def recommend_calibrated_gear(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str = "medium",
        repo_stack: str = "unknown",
        epistemic_uncertainty: float | None = None,
        min_gear: str = "eco",
        max_gear: str = "overdrive",
        seed: int | None = None,
        cost_weight: float | None = None,
        latency_weight: float | None = None,
        gear_order: Sequence[str] | None = None,
        cfg: dict[str, Any] | None = None,
        task_spec: Mapping[str, Any] | None = None,
        feature_vector: RoutingFeatureVectorV1 | None = None,
        emit_ledger: bool = True,
    ) -> BanditSelection:
        """Select a gear calibrated by empirical posteriors and epistemic uncertainty."""
        return self.select(
            level=level,
            role=role,
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
            epistemic_uncertainty=epistemic_uncertainty,
            min_gear=min_gear,
            max_gear=max_gear,
            seed=seed,
            cost_weight=cost_weight,
            latency_weight=latency_weight,
            gear_order=gear_order,
            cfg=cfg,
            task_spec=task_spec,
            feature_vector=feature_vector,
            emit_ledger=emit_ledger,
        )
