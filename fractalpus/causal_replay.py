"""Causal replay, counterfactual blame attribution, doubly-robust OPE, and vouch contracts.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
Thin backward-compatible facade over `fractalpus.causal_replay_cells` (SING-18B #9804).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from fractalpus.bus.causal_trace_reducer import (
    BlameScore,
    CausalEdgeIndex,
    CausalNode,
    ExecutionDAG,
    LoggedTrace,
    ReducedTraceState,
    ReplayDiffReport,
    ReplayDivergence,
    WaveExecutionFactor,
    _extract_outcome,  # noqa: F401
    _extract_spurious_factors,  # noqa: F401
    _normalize_complexity,  # noqa: F401
    _normalize_historical_traces,  # noqa: F401
    _normalize_overlay_value,  # noqa: F401
    _pick_first,  # noqa: F401
    _require_finite_float,  # noqa: F401
    _sanitize_value,  # noqa: F401
    _to_float,  # noqa: F401
    _utc_now_iso,  # noqa: F401
    _values_equal,  # noqa: F401
    build_causal_edge_index,
    build_wave_execution_dag,
    diff_replay_traces,
    reduce_causal_trace,
    sanitize_text,
)
from fractalpus.causal_replay_cells.blame_ledger import (
    _HEX_ADDR_RE,  # noqa: F401
    _LINE_NUM_RE,  # noqa: F401
    CAUSAL_BLAME_LEDGER_FILENAME,
    CAUSAL_BLAME_SCHEMA_VERSION,
    _normalize_signature_fragment,  # noqa: F401
    _run_self_test,
    append_causal_blame_record,
    build_retire_causal_blame_record,
    compute_failure_signature,
    load_causal_blame_records,
)
from fractalpus.causal_replay_cells.scm_and_ope import (
    CausalSCM,
    DoublyRobustOPE,
    OPEResult,
    VouchAuditReceipt,
    VouchContract,
    _normalize_routing_trace,  # noqa: F401
    evaluate_routing_policy_dr_ope,
)
from fractalpus.causal_replay_cells.squad_synergy import (
    _GENERALIST_ARM_LABELS,  # noqa: F401
    _VALID_MEMBER_STATUSES,  # noqa: F401
    _VALID_SQUAD_RECOMMENDATIONS,  # noqa: F401
    SquadMemberAttributionV1,
    SquadSynergyAttributionV1,
    attribute_squad_synergy,
)
from fractalpus.causal_replay_cells.wave_attribution import (
    _DEFAULT_CUSTOM_PRIOR_WEIGHT,  # noqa: F401
    _DEFAULT_PRIOR_WEIGHTS,  # noqa: F401
    _EPSILON,  # noqa: F401
    _VALID_RSI_ACTIONS,  # noqa: F401
    WaveAttributionEntry,
    WaveCausalAttributionReport,
    _build_rsi_recommendation,  # noqa: F401
    _direction_from_shapley,  # noqa: F401
    attribute_wave_cohort,
    attribute_wave_outcome,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    build_rsi_recommendation as _build_rsi_recommendation_cell,  # noqa: F401
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    direction_from_shapley as _direction_from_shapley_cell,  # noqa: F401
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_routing_trace_kwargs as _extract_routing_trace_kwargs,  # noqa: F401
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_signature_fragment as _normalize_signature_fragment_cell,  # noqa: F401
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    or_blame_mechanism as _or_blame_mechanism,  # noqa: F401
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    to_bool as _to_bool,  # noqa: F401
)

__all__ = [
    "CAUSAL_BLAME_LEDGER_FILENAME",
    "CAUSAL_BLAME_SCHEMA_VERSION",
    "BlameScore",
    "CausalEdgeIndex",
    "CausalNode",
    "CausalSCM",
    "DoublyRobustOPE",
    "ExecutionDAG",
    "LoggedTrace",
    "OPEResult",
    "ReducedTraceState",
    "ReplayDiffReport",
    "ReplayDivergence",
    "SquadMemberAttributionV1",
    "SquadSynergyAttributionV1",
    "VouchAuditReceipt",
    "VouchContract",
    "WaveAttributionEntry",
    "WaveCausalAttributionReport",
    "WaveExecutionFactor",
    "append_causal_blame_record",
    "attribute_squad_synergy",
    "attribute_wave_cohort",
    "attribute_wave_outcome",
    "build_causal_edge_index",
    "build_retire_causal_blame_record",
    "build_wave_execution_dag",
    "compute_failure_signature",
    "diff_replay_traces",
    "evaluate_routing_policy_dr_ope",
    "load_causal_blame_records",
    "main",
    "reduce_causal_trace",
    "sanitize_text",
]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fractalpus causal replay module.")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test.")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
