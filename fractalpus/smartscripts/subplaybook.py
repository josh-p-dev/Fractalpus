"""Backward-compat facade re-exporting sub-playbook composition from `dag_executor`.

# Reason: Preserves legacy `subplaybook` imports & CLI probe during Wave 4A executor unification (#3805). Expiry: 2027-03-01
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from fractalpus.smartscripts.dag_executor import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookContractError,
    SubPlaybookCycleError,
    SubPlaybookDepthError,
    SubPlaybookError,
    SubPlaybookReceipt,
    apply_output_namespace,
    bind_parameters,
    compute_acyclic_depth,
    detect_call_graph_cycles,
    parse_immutable_ref,
    validate_contract_values,
)
from fractalpus.smartscripts.dag_executor import main as _dag_main

__all__ = [
    "SubPlaybookCache",
    "SubPlaybookComposer",
    "SubPlaybookContract",
    "SubPlaybookContractError",
    "SubPlaybookCycleError",
    "SubPlaybookDepthError",
    "SubPlaybookError",
    "SubPlaybookReceipt",
    "apply_output_namespace",
    "bind_parameters",
    "compute_acyclic_depth",
    "detect_call_graph_cycles",
    "parse_immutable_ref",
    "validate_contract_values",
]


def main(argv: Sequence[str] | None = None) -> int:
    """Delegate sub-playbook CLI self-probe to the unified `dag_executor` entrypoint."""
    return _dag_main(argv)


if __name__ == "__main__":
    sys.exit(main())
