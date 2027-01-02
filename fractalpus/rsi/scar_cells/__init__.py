"""Focused Strangler-Fig cells for ``fractalpus.rsi.scar_compiler``.

Modules in this package must never import ``fractalpus.rsi.scar_compiler``
to prevent circular imports.
"""

from __future__ import annotations

from fractalpus.rsi.scar_cells.guard_emission import (
    COMPILED_GUARDS_RELPATH,
    COMPILED_RULES_RELPATH,
    COMPILED_TABLETS_RELPATH,
    DEFAULT_EXPIRES_AFTER_WAVES,
    DEFAULT_TABLET_EXPIRY_DAYS,
    GRAVEYARD_RELPATH,
    PRUNING_RECEIPTS_RELPATH,
    SCHEMA_VERSION,
    CompiledScarRule,
    compile_preflight_checks,
    compile_preflight_s0_rule_table,
    compile_rule_to_arrival_tablet,
    compile_rule_to_guard_descriptor,
    evaluate_compiled_preflight_checks,
    evaluate_preflight_s0_command,
    prune_compiled_scars_and_guards,
    self_test_scar_rule,
    synthesize_candidate_rule,
)
from fractalpus.rsi.scar_cells.rule_extraction import (
    SCAR_CATEGORIES,
    SCAR_PIPELINE_RECEIPT_SCHEMA,
    SCAR_PIPELINE_SMARTSCRIPT_RELPATH,
    extract_structural_facts_s0,
    is_autophagy_literal_drift_noise,
    parse_astra_findings,
    resolve_wave_id,
    run_scar_pipeline_3gear,
    summarize_scar_s0_receipts,
)

__all__ = [
    "COMPILED_GUARDS_RELPATH",
    "COMPILED_RULES_RELPATH",
    "COMPILED_TABLETS_RELPATH",
    "DEFAULT_EXPIRES_AFTER_WAVES",
    "DEFAULT_TABLET_EXPIRY_DAYS",
    "GRAVEYARD_RELPATH",
    "PRUNING_RECEIPTS_RELPATH",
    "SCAR_CATEGORIES",
    "SCAR_PIPELINE_RECEIPT_SCHEMA",
    "SCAR_PIPELINE_SMARTSCRIPT_RELPATH",
    "SCHEMA_VERSION",
    "CompiledScarRule",
    "compile_preflight_checks",
    "compile_preflight_s0_rule_table",
    "compile_rule_to_arrival_tablet",
    "compile_rule_to_guard_descriptor",
    "evaluate_compiled_preflight_checks",
    "evaluate_preflight_s0_command",
    "extract_structural_facts_s0",
    "is_autophagy_literal_drift_noise",
    "parse_astra_findings",
    "prune_compiled_scars_and_guards",
    "resolve_wave_id",
    "run_scar_pipeline_3gear",
    "self_test_scar_rule",
    "summarize_scar_s0_receipts",
    "synthesize_candidate_rule",
]
