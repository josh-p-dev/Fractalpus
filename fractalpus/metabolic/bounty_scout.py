# wiring-exempt: reason=Staged Rev 71 OURO02 module wired by OURO01 metabolic CLI/init (#2897) expiry=2027-01-31
"""Metabolic bounty discovery, saturation filtering, and EV/VOI ranking."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
from typing import Any
from urllib.parse import urlencode

try:
    from fractalpus.metabolic import ledger as _ledger_module
except ImportError:
    _ledger_module = None  # type: ignore[assignment]

try:
    from fractalpus.sovereign import squad_process as _squad_process_module
except ImportError:
    _squad_process_module = None  # type: ignore[assignment]

try:
    from fractalpus.sovereign import hyper_squad_runner as _hyper_squad_runner_module
except ImportError:
    _hyper_squad_runner_module = None  # type: ignore[assignment]

try:
    from fractalpus import effective_work as _effective_work_module
except ImportError:
    _effective_work_module = None  # type: ignore[assignment]

_LEDGER_AVAILABLE = _ledger_module is not None
_SQUAD_PROCESS_AVAILABLE = _squad_process_module is not None
_HYPER_SQUAD_RUNNER_AVAILABLE = _hyper_squad_runner_module is not None
_EFFECTIVE_WORK_AVAILABLE = _effective_work_module is not None

SUPPORTED_SOURCES: tuple[str, ...] = (
    "github",
    "algora",
    "polar",
    "opire",
    "sherlock",
    "code4rena",
    "huntr",
)
DECISION_EFFECT_PRODUCER = "metabolic.bounty_scout"

_DEFAULT_SATURATION_THRESHOLD = 3
_VALID_JEV_OUTCOMES: frozenset[str] = frozenset({"act", "escalate", "hold"})
_PAYLOAD_LIST_KEYS: tuple[str, ...] = (
    "items",
    "bounties",
    "opportunities",
    "results",
    "data",
)
_SOURCE_BASE_URLS: dict[str, str] = {
    "github": "https://api.github.com/search/issues",
    "algora": "https://console.algora.io/api/bounties",
    "polar": "https://api.polar.sh/v1/issues",
    "opire": "https://api.opire.dev/v1/rewards",
    "sherlock": "https://audits.sherlock.xyz/api/contests",
    "code4rena": "https://code4rena.com/api/contests",
    "huntr": "https://huntr.com/api/bounties",
}
_POSITIVE_LABELS: frozenset[str] = frozenset(
    {
        "good first issue",
        "good-first-issue",
        "help wanted",
        "help-wanted",
        "easy",
        "small",
        "bug",
        "regression",
        "documentation",
        "docs",
        "typo",
        "test",
        "tests",
    }
)
_COMPLEX_LABELS: frozenset[str] = frozenset(
    {
        "hard",
        "research",
        "architecture",
        "epic",
        "refactor",
        "security",
        "audit",
        "critical",
    }
)
_MONEY_PATTERN = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")


@dataclass(frozen=True)
class BountyOpportunity:
    """Normalized representation of an external bounty opportunity."""

    opportunity_id: str
    source: str
    repo: str
    title: str
    url: str
    bounty_usd: float
    currency: str = "USD"
    labels: tuple[str, ...] = ()
    state: str = "open"
    open_prs_count: int = 0
    has_merged_pr: bool = False
    competing_pr_urls: tuple[str, ...] = ()
    is_source_available: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RankedOpportunity:
    """Scored bounty opportunity with EV, VOI, and Jev triage outcome."""

    opportunity: BountyOpportunity
    ev_usd: float
    voi_score: float
    estimated_solve_prob: float
    estimated_cost_usd: float
    jev_outcome: str
    rationale: str


@dataclass(frozen=True)
class ScoutReport:
    """Result of filtering, ranking, and triaging discovered opportunities."""

    discovered_count: int
    filtered_saturated_count: int
    ranked: tuple[RankedOpportunity, ...]
    decision_effect: dict[str, Any]


def _normalize_sources(sources: Sequence[str]) -> tuple[str, ...]:
    """Normalize, validate, and deduplicate requested bounty sources."""
    supported = frozenset(SUPPORTED_SOURCES)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in sources:
        if not isinstance(raw, str):
            raise ValueError(f"Unsupported bounty source: {raw!r}")
        name = raw.strip().lower()
        if not name or name not in supported:
            raise ValueError(
                f"Unsupported bounty source {raw!r}; expected one of {SUPPORTED_SOURCES}"
            )
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return tuple(normalized)


def _build_source_url(source: str, query: str | None) -> str:
    """Build the discovery endpoint URL for a normalized source and optional query."""
    base_url = _SOURCE_BASE_URLS[source]
    if source == "github":
        q = query.strip() if query else ""
        full_query = f"is:issue is:open label:bounty {q}".strip() if q else "is:issue is:open label:bounty"
        return f"{base_url}?{urlencode({'q': full_query})}"
    if query and query.strip():
        return f"{base_url}?{urlencode({'q': query.strip()})}"
    return base_url


def _build_source_headers(source: str) -> dict[str, str]:
    """Build secret-free HTTP request headers for a bounty source."""
    headers = {
        "Accept": "application/json",
        "User-Agent": "fractalpus-metabolic-bounty-scout/1.0",
    }
    if source == "github":
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return headers


def _extract_payload_records(payload: dict[str, Any] | list[Any]) -> list[Mapping[str, Any]]:
    """Extract mapping records from a dict or list API payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, Mapping)]
    if isinstance(payload, Mapping):
        for key in _PAYLOAD_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, Mapping)]
        if any(
            key in payload
            for key in ("opportunity_id", "id", "title", "url", "html_url")
        ):
            return [payload]
        return []
    raise TypeError(f"Expected dict or list JSON payload, got {type(payload).__name__}")


def _finite_float(value: Any, default: float = 0.0) -> float:
    """Convert a numeric or currency-formatted value to a finite float."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else default
    if isinstance(value, str):
        match = _MONEY_PATTERN.search(value.strip())
        if match:
            parsed = float(match.group(0).replace(",", ""))
            return parsed if math.isfinite(parsed) else default
    return default


def _non_negative_int(value: Any, default: int = 0) -> int:
    """Convert a value to a non-negative integer."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return default


def _clamp_prob(value: Any, default: float = 0.0) -> float:
    """Clamp a probability or normalized score into [0.0, 1.0]."""
    return min(1.0, max(0.0, _finite_float(value, default=default)))


def _extract_repo(record: Mapping[str, Any]) -> str:
    """Extract a canonical owner/repo identifier from a raw record."""
    for key in ("repo", "repository", "repo_name", "full_name"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            full_name = value.get("full_name") or value.get("name")
            if isinstance(full_name, str) and full_name.strip():
                return full_name.strip()
    for key in ("repository_url", "repo_url"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            cleaned = value.strip().rstrip("/")
            if "/repos/" in cleaned:
                return cleaned.split("/repos/", 1)[1]
            return cleaned
    for key in ("organization", "org"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_amount_and_currency(record: Mapping[str, Any]) -> tuple[float, str]:
    """Extract bounty amount in USD and currency code from a raw record."""
    currency = "USD"
    raw_currency = record.get("currency")
    if isinstance(raw_currency, str) and raw_currency.strip():
        currency = raw_currency.strip().upper()

    for key in (
        "bounty_usd",
        "reward_usd",
        "amount_usd",
        "prize_pool_usd",
        "prize_usd",
        "amount",
        "reward",
        "bounty",
    ):
        if key not in record or record[key] is None:
            continue
        value = record[key]
        if isinstance(value, Mapping):
            nested_currency = value.get("currency")
            if isinstance(nested_currency, str) and nested_currency.strip():
                currency = nested_currency.strip().upper()
            for nested_key in ("amount_usd", "usd", "amount", "value"):
                if nested_key in value and value[nested_key] is not None:
                    return max(0.0, _finite_float(value[nested_key])), currency
            continue
        return max(0.0, _finite_float(value)), currency
    return 0.0, currency


def _extract_labels(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract normalized label strings from a raw record."""
    raw_labels = record.get("labels")
    if not isinstance(raw_labels, (list, tuple)):
        return ()
    labels: list[str] = []
    for item in raw_labels:
        if isinstance(item, str) and item.strip():
            labels.append(item.strip())
        elif isinstance(item, Mapping):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                labels.append(name.strip())
    return tuple(labels)


def _extract_pr_urls(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract competing pull request URLs from a raw record."""
    for key in ("competing_pr_urls", "open_pr_urls", "linked_pr_urls", "pull_requests"):
        raw = record.get(key)
        if not isinstance(raw, (list, tuple)):
            continue
        urls: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
            elif isinstance(item, Mapping):
                url = item.get("html_url") or item.get("url")
                if isinstance(url, str) and url.strip():
                    urls.append(url.strip())
        return tuple(urls)
    return ()


def _extract_has_merged_pr(record: Mapping[str, Any]) -> bool:
    """Detect whether a raw record indicates an already-merged pull request."""
    for key in ("has_merged_pr", "merged_pr", "is_merged", "merged"):
        if key in record and isinstance(record[key], bool):
            return record[key]
    pr_info = record.get("pull_request")
    if isinstance(pr_info, Mapping) and pr_info.get("merged_at"):
        return True
    return False


def _extract_source_available(record: Mapping[str, Any]) -> bool:
    """Determine source availability from a raw record."""
    if isinstance(record.get("is_source_available"), bool):
        return record["is_source_available"]
    if isinstance(record.get("source_available"), bool):
        return record["source_available"]
    if isinstance(record.get("unavailable"), bool):
        return not record["unavailable"]
    return True


def _parse_opportunity(
    source: str,
    record: Mapping[str, Any],
    index: int,
) -> BountyOpportunity:
    """Parse a single mapping record into a normalized BountyOpportunity."""
    url_raw = (
        record.get("url")
        or record.get("html_url")
        or record.get("issue_url")
        or record.get("link")
        or ""
    )
    url = str(url_raw).strip()

    opp_id_raw = (
        record.get("opportunity_id")
        or record.get("id")
        or record.get("number")
        or record.get("slug")
        or url
        or f"{source}-{index}"
    )
    opportunity_id = str(opp_id_raw).strip()

    title_raw = record.get("title") or record.get("name") or record.get("summary") or ""
    title = str(title_raw).strip()
    repo = _extract_repo(record)
    bounty_usd, currency = _extract_amount_and_currency(record)
    labels = _extract_labels(record)
    state_raw = record.get("state") or record.get("status") or "open"
    state = str(state_raw).strip().lower()
    competing_pr_urls = _extract_pr_urls(record)

    open_prs_raw = None
    for key in ("open_prs_count", "competing_prs_count", "linked_prs_count", "pr_count"):
        if key in record and record[key] is not None:
            open_prs_raw = record[key]
            break
    open_prs_count = (
        _non_negative_int(open_prs_raw)
        if open_prs_raw is not None
        else len(competing_pr_urls)
    )
    has_merged_pr = _extract_has_merged_pr(record)
    is_source_available = _extract_source_available(record)

    raw_meta = record.get("metadata")
    metadata: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

    return BountyOpportunity(
        opportunity_id=opportunity_id,
        source=source,
        repo=repo,
        title=title,
        url=url,
        bounty_usd=bounty_usd,
        currency=currency,
        labels=labels,
        state=state,
        open_prs_count=open_prs_count,
        has_merged_pr=has_merged_pr,
        competing_pr_urls=competing_pr_urls,
        is_source_available=is_source_available,
        metadata=metadata,
    )


def discover_bounties(
    sources: Sequence[str] = SUPPORTED_SOURCES,
    *,
    http_get: Callable[[str, Mapping[str, str]], dict[str, Any] | list[Any]] | None = None,
    queries: Sequence[str] = (),
) -> list[BountyOpportunity]:
    """Discover bounty opportunities from supported sources via injected HTTP transport.

    Returns an empty list when ``http_get`` is ``None`` so no unsolicited network
    calls are made.
    """
    normalized_sources = _normalize_sources(sources)
    if http_get is None:
        return []

    query_list: list[str | None] = [q for q in queries if isinstance(q, str) and q.strip()]
    if not query_list:
        query_list = [None]

    discovered: list[BountyOpportunity] = []
    seen_keys: set[tuple[str, str]] = set()
    seen_urls: set[str] = set()

    for source in normalized_sources:
        headers = _build_source_headers(source)
        for query in query_list:
            endpoint_url = _build_source_url(source, query)
            payload = http_get(endpoint_url, headers)
            if payload is None:
                continue
            records = _extract_payload_records(payload)
            for idx, record in enumerate(records):
                opp = _parse_opportunity(source, record, idx)
                dedup_key = (opp.source, opp.opportunity_id)
                if dedup_key in seen_keys:
                    continue
                if opp.url and opp.url in seen_urls:
                    continue
                seen_keys.add(dedup_key)
                if opp.url:
                    seen_urls.add(opp.url)
                discovered.append(opp)

    return discovered


def _competing_pr_count(opp: BountyOpportunity) -> int:
    """Return the effective competing PR count for an opportunity."""
    return max(_non_negative_int(opp.open_prs_count), len(opp.competing_pr_urls))


def filter_saturated_opportunities(
    opportunities: Sequence[BountyOpportunity],
    *,
    max_competing_prs: int | None = None,
) -> tuple[list[BountyOpportunity], list[BountyOpportunity]]:
    """Split opportunities into ``(kept, filtered_out)`` based on saturation rules."""
    if max_competing_prs is not None:
        if (
            isinstance(max_competing_prs, bool)
            or not isinstance(max_competing_prs, int)
            or max_competing_prs < 0
        ):
            raise ValueError(
                f"max_competing_prs must be a non-negative int or None, got {max_competing_prs!r}"
            )

    kept: list[BountyOpportunity] = []
    filtered_out: list[BountyOpportunity] = []

    for opp in opportunities:
        is_open = opp.state.strip().lower() == "open"
        competing = _competing_pr_count(opp)
        if max_competing_prs is None:
            is_saturated = competing >= _DEFAULT_SATURATION_THRESHOLD
        else:
            is_saturated = competing > max_competing_prs

        if (
            not is_open
            or opp.has_merged_pr is True
            or not opp.is_source_available
            or is_saturated
        ):
            filtered_out.append(opp)
        else:
            kept.append(opp)

    return kept, filtered_out


def _default_mind_estimate(opp: BountyOpportunity) -> tuple[float, float, float]:
    """Return heuristic ``(solve_prob, cost_usd, uncertainty)`` for an opportunity."""
    competing = _competing_pr_count(opp)
    lower_labels = {label.strip().lower() for label in opp.labels}

    solve_prob = 0.62 - (0.12 * competing)
    cost_usd = 4.0 + (1.5 * competing)
    uncertainty = 0.25 + (0.08 * competing)

    positive_hits = len(lower_labels & _POSITIVE_LABELS)
    complex_hits = len(lower_labels & _COMPLEX_LABELS)
    solve_prob += 0.07 * positive_hits
    solve_prob -= 0.11 * complex_hits
    cost_usd += 3.0 * complex_hits
    cost_usd -= 0.75 * positive_hits
    uncertainty += 0.12 * complex_hits

    if opp.source.strip().lower() in {"sherlock", "code4rena"}:
        solve_prob -= 0.18
        cost_usd += 8.0
        uncertainty += 0.2

    solve_prob = min(0.95, max(0.05, solve_prob))
    cost_usd = max(1.0, cost_usd)
    uncertainty = min(1.0, max(0.05, uncertainty))
    return solve_prob, cost_usd, uncertainty


def _normalize_jev_outcome(raw_outcome: Any) -> str:
    """Validate and normalize a Jev triage outcome."""
    if not isinstance(raw_outcome, str):
        raise ValueError(
            f"Invalid jev_outcome {raw_outcome!r}; expected one of {sorted(_VALID_JEV_OUTCOMES)}"
        )
    normalized = raw_outcome.strip().lower()
    if normalized not in _VALID_JEV_OUTCOMES:
        raise ValueError(
            f"Invalid jev_outcome {raw_outcome!r}; expected one of {sorted(_VALID_JEV_OUTCOMES)}"
        )
    return normalized


def rank_opportunities_ev_voi(
    opportunities: Sequence[BountyOpportunity],
    *,
    mind_evaluator: Callable[[BountyOpportunity], Mapping[str, Any]] | None = None,
    jev_evaluator: Callable[[BountyOpportunity, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    consumer_id: str = "metabolic.sandbox_solver",
) -> ScoutReport:
    """Filter saturated opportunities, rank by EV/VOI, and emit a DecisionEffectV1 record."""
    if not isinstance(consumer_id, str) or not consumer_id.strip():
        raise ValueError("consumer_id must be a non-empty string")
    normalized_consumer_id = consumer_id.strip()
    if normalized_consumer_id == DECISION_EFFECT_PRODUCER:
        raise ValueError(
            f"consumer_id must be distinct from producer_id ({DECISION_EFFECT_PRODUCER!r})"
        )

    kept, filtered_out = filter_saturated_opportunities(opportunities)
    ranked_items: list[RankedOpportunity] = []

    for opp in kept:
        competing = _competing_pr_count(opp)
        default_prob, default_cost, default_uncertainty = _default_mind_estimate(opp)

        mind_context: dict[str, Any] = {}
        mind_rationale = ""
        voi_bonus = 0.0
        explicit_voi: Any = None
        uncertainty = default_uncertainty

        if mind_evaluator is not None:
            raw_mind = mind_evaluator(opp)
            if not isinstance(raw_mind, Mapping):
                raise TypeError(
                    f"mind_evaluator must return a Mapping, got {type(raw_mind).__name__}"
                )
            mind_context.update(raw_mind)
            solve_prob = _clamp_prob(
                raw_mind.get("estimated_solve_prob", raw_mind.get("solve_prob", default_prob)),
                default=default_prob,
            )
            cost_usd = max(
                0.0,
                _finite_float(
                    raw_mind.get("estimated_cost_usd", raw_mind.get("cost_usd", default_cost)),
                    default=default_cost,
                ),
            )
            voi_bonus = _finite_float(raw_mind.get("voi_bonus", 0.0), default=0.0)
            if "uncertainty" in raw_mind:
                uncertainty = _clamp_prob(raw_mind["uncertainty"], default=default_uncertainty)
            if "voi_score" in raw_mind and raw_mind["voi_score"] is not None:
                explicit_voi = raw_mind["voi_score"]
            mind_rationale = str(raw_mind.get("rationale", "")).strip()
        else:
            solve_prob = default_prob
            cost_usd = default_cost

        ev_usd = round((opp.bounty_usd * solve_prob) - cost_usd, 4)
        if explicit_voi is not None:
            voi_score = round(_finite_float(explicit_voi, default=0.0), 4)
        else:
            competition_bonus = max(0.0, (_DEFAULT_SATURATION_THRESHOLD - competing) * 5.0)
            uncertainty_value = uncertainty * max(opp.bounty_usd * 0.05, 0.0)
            voi_score = round(
                (ev_usd * (0.5 + 0.5 * solve_prob))
                + competition_bonus
                + uncertainty_value
                + voi_bonus,
                4,
            )

        mind_context.update(
            {
                "estimated_solve_prob": solve_prob,
                "estimated_cost_usd": cost_usd,
                "ev_usd": ev_usd,
                "voi_score": voi_score,
                "uncertainty": uncertainty,
            }
        )

        jev_rationale = ""
        if jev_evaluator is not None:
            raw_jev = jev_evaluator(opp, mind_context)
            if not isinstance(raw_jev, Mapping):
                raise TypeError(
                    f"jev_evaluator must return a Mapping, got {type(raw_jev).__name__}"
                )
            jev_outcome = _normalize_jev_outcome(
                raw_jev.get("jev_outcome", raw_jev.get("outcome"))
            )
            jev_rationale = str(raw_jev.get("rationale", "")).strip()
        else:
            if ev_usd > 0.0 and solve_prob >= 0.35:
                jev_outcome = "act"
            elif ev_usd > 0.0 or (opp.bounty_usd >= 1000.0 and uncertainty >= 0.5):
                jev_outcome = "escalate"
            else:
                jev_outcome = "hold"

        rationale_parts = [
            part for part in (mind_rationale, jev_rationale) if part
        ]
        if rationale_parts:
            rationale = " | ".join(rationale_parts)
        else:
            rationale = (
                f"ev_usd={ev_usd:.2f}, solve_prob={solve_prob:.2f}, "
                f"cost_usd={cost_usd:.2f}, competing_prs={competing}, "
                f"jev_outcome={jev_outcome}"
            )

        ranked_items.append(
            RankedOpportunity(
                opportunity=opp,
                ev_usd=ev_usd,
                voi_score=voi_score,
                estimated_solve_prob=solve_prob,
                estimated_cost_usd=cost_usd,
                jev_outcome=jev_outcome,
                rationale=rationale,
            )
        )

    ranked_items.sort(
        key=lambda item: (
            item.voi_score,
            item.ev_usd,
            item.opportunity.bounty_usd,
            item.opportunity.opportunity_id,
        ),
        reverse=True,
    )
    ranked_tuple = tuple(ranked_items)

    discovered_count = len(opportunities)
    filtered_saturated_count = len(filtered_out)
    ranked_count = len(ranked_tuple)
    observed_work = discovered_count > 0 or ranked_count > 0

    decision_effect: dict[str, Any] = {
        "schema": "DecisionEffectV1",
        "producer_id": DECISION_EFFECT_PRODUCER,
        "consumer_id": normalized_consumer_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "default_on": True,
        "activation_mode": "default_on",
        "activation_mechanism": "metabolic.bounty_scout.rank_opportunities_ev_voi",
        "provenance": "live_execution",
        "crashes": 0,
        "state": "EFFECTIVE" if observed_work else "INVOKED",
        "action": "rank_opportunities_ev_voi",
        "behavioral_delta": {
            "discovered_count": discovered_count,
            "filtered_saturated_count": filtered_saturated_count,
            "ranked_count": ranked_count,
            "changed": observed_work,
        },
        "metrics": {
            "discovered_count": discovered_count,
            "filtered_saturated_count": filtered_saturated_count,
            "ranked_count": ranked_count,
            "act_count": sum(1 for item in ranked_tuple if item.jev_outcome == "act"),
            "escalate_count": sum(1 for item in ranked_tuple if item.jev_outcome == "escalate"),
            "hold_count": sum(1 for item in ranked_tuple if item.jev_outcome == "hold"),
            "top_ev_usd": ranked_tuple[0].ev_usd if ranked_tuple else 0.0,
            "top_voi_score": ranked_tuple[0].voi_score if ranked_tuple else 0.0,
        },
        "metadata": {
            "ledger_available": _LEDGER_AVAILABLE,
            "squad_process_available": _SQUAD_PROCESS_AVAILABLE,
            "hyper_squad_runner_available": _HYPER_SQUAD_RUNNER_AVAILABLE,
            "effective_work_available": _EFFECTIVE_WORK_AVAILABLE,
            "used_mind_evaluator": mind_evaluator is not None,
            "used_jev_evaluator": jev_evaluator is not None,
        },
    }

    return ScoutReport(
        discovered_count=len(opportunities),
        filtered_saturated_count=len(filtered_out),
        ranked=ranked_tuple,
        decision_effect=decision_effect,
    )


__all__ = [
    "BountyOpportunity",
    "DECISION_EFFECT_PRODUCER",
    "RankedOpportunity",
    "SUPPORTED_SOURCES",
    "ScoutReport",
    "discover_bounties",
    "filter_saturated_opportunities",
    "rank_opportunities_ev_voi",
]
