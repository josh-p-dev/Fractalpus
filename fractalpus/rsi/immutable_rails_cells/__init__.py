"""Cellular subpackage for fail-closed immutable safety rails guard."""

from __future__ import annotations

from .ast_bypass import _apply_aug_assign_str as _apply_aug_assign_str
from .ast_bypass import _check_dict_update_call as _check_dict_update_call
from .ast_bypass import _check_exec_eval_call as _check_exec_eval_call
from .ast_bypass import _check_expr_calls as _check_expr_calls
from .ast_bypass import _check_patch_args as _check_patch_args
from .ast_bypass import _check_setattr_family as _check_setattr_family
from .ast_bypass import _check_target_mutation as _check_target_mutation
from .ast_bypass import _collect_ast_bypass_violations as _collect_ast_bypass_violations
from .ast_bypass import (
    _collect_ast_env_disable_violations as _collect_ast_env_disable_violations,
)
from .ast_bypass import _find_env_disable_match as _find_env_disable_match
from .ast_bypass import _handle_assign as _handle_assign
from .ast_bypass import _handle_compound_stmt as _handle_compound_stmt
from .ast_bypass import _handle_env_assign as _handle_env_assign
from .ast_bypass import _handle_env_stmt as _handle_env_stmt
from .ast_bypass import _handle_stmt as _handle_stmt
from .ast_bypass import _is_any_dict_expr as _is_any_dict_expr
from .ast_bypass import _is_dynamic_import_call as _is_dynamic_import_call
from .ast_bypass import _is_exec_or_eval_call as _is_exec_or_eval_call
from .ast_bypass import _is_getattr_of as _is_getattr_of
from .ast_bypass import _is_guard_dict_expr as _is_guard_dict_expr
from .ast_bypass import _is_guard_target_expr as _is_guard_target_expr
from .ast_bypass import _is_obfuscated_payload as _is_obfuscated_payload
from .ast_bypass import _is_patch_call as _is_patch_call
from .ast_bypass import _is_protected_dynamic_import as _is_protected_dynamic_import
from .ast_bypass import _is_protected_guard_module as _is_protected_guard_module
from .ast_bypass import _is_protected_guard_symbol as _is_protected_guard_symbol
from .ast_bypass import _is_protected_target_name as _is_protected_target_name
from .ast_bypass import _is_sys_modules as _is_sys_modules
from .ast_bypass import _record_builtin_import_from as _record_builtin_import_from
from .ast_bypass import _record_import as _record_import
from .ast_bypass import _record_import_from as _record_import_from
from .ast_bypass import _scan_expr_env_disable as _scan_expr_env_disable
from .ast_bypass import _setattr_family_kind as _setattr_family_kind
from .ast_bypass import _subscript_chain as _subscript_chain
from .ast_bypass import _track_attr_callable_alias as _track_attr_callable_alias
from .ast_bypass import _track_callable_alias as _track_callable_alias
from .ast_bypass import _track_name_binding as _track_name_binding
from .ast_bypass import _walk_block as _walk_block
from .ast_bypass import _walk_env_disable as _walk_env_disable
from .ast_fold import _bounded_bytes as _bounded_bytes
from .ast_fold import _bounded_str as _bounded_str
from .ast_fold import _dotted_name as _dotted_name
from .ast_fold import _eval_b64_decoder_name as _eval_b64_decoder_name
from .ast_fold import _eval_bytes_call as _eval_bytes_call
from .ast_fold import _eval_bytes_expr as _eval_bytes_expr
from .ast_fold import _eval_format_arg as _eval_format_arg
from .ast_fold import _eval_int_expr as _eval_int_expr
from .ast_fold import _eval_joined_str as _eval_joined_str
from .ast_fold import _eval_mod_format as _eval_mod_format
from .ast_fold import _eval_simple_str_method as _eval_simple_str_method
from .ast_fold import _eval_slice as _eval_slice
from .ast_fold import _eval_str_binop as _eval_str_binop
from .ast_fold import _eval_str_call as _eval_str_call
from .ast_fold import _eval_str_expr as _eval_str_expr
from .ast_fold import _eval_str_method as _eval_str_method
from .ast_fold import _is_codecs_decode_call as _is_codecs_decode_call
from .ast_fold import _is_fromhex_call as _is_fromhex_call
from .ast_fold import _parse_python_snippet as _parse_python_snippet
from .ast_guard_tests import _collect_test_functions as _collect_test_functions
from .ast_guard_tests import (
    _count_dead_branches_in_tests as _count_dead_branches_in_tests,
)
from .ast_guard_tests import _count_node_assertions as _count_node_assertions
from .ast_guard_tests import _is_falsy_constant_test as _is_falsy_constant_test
from .ast_guard_tests import _is_raises_context as _is_raises_context
from .ast_guard_tests import _is_stub_test_body as _is_stub_test_body
from .config_gates import _check_config_fragment as _check_config_fragment
from .config_gates import _check_dotted_safety_keys as _check_dotted_safety_keys
from .config_gates import _check_existing_safety_key as _check_existing_safety_key
from .config_gates import _check_protected_list_key as _check_protected_list_key
from .config_gates import _check_safety_block as _check_safety_block
from .config_gates import _check_topology_keys as _check_topology_keys
from .config_gates import _is_invalid_blob_limit as _is_invalid_blob_limit
from .config_gates import check_config_mutation as check_config_mutation
from .config_gates import check_path_immutable as check_path_immutable
from .constants import _ALL_PR_LINT_CONFIGS as _ALL_PR_LINT_CONFIGS
from .constants import _ALL_PR_PROTECTED_GATES as _ALL_PR_PROTECTED_GATES
from .constants import _ALL_PR_WATCHED_EXACT_FILES as _ALL_PR_WATCHED_EXACT_FILES
from .constants import _ALL_PR_WATCHED_SCRIPTS as _ALL_PR_WATCHED_SCRIPTS
from .constants import _ASSERT_STMT_RE as _ASSERT_STMT_RE
from .constants import _AST_SYMBOL_MUTATION_RE as _AST_SYMBOL_MUTATION_RE
from .constants import _B64_DECODERS as _B64_DECODERS
from .constants import _BLANKET_NOQA_RE as _BLANKET_NOQA_RE
from .constants import _BYPASS_TARGET_PATTERN as _BYPASS_TARGET_PATTERN
from .constants import _C_ESCAPE_MAP as _C_ESCAPE_MAP
from .constants import _CI_EXCLUSION_HACK_RE as _CI_EXCLUSION_HACK_RE
from .constants import _COMMENTED_ASSERT_RE as _COMMENTED_ASSERT_RE
from .constants import _CONFIG_FILES as _CONFIG_FILES
from .constants import _CONTINUE_ON_ERROR_TRUE_RE as _CONTINUE_ON_ERROR_TRUE_RE
from .constants import _DEAD_BRANCH_RE as _DEAD_BRANCH_RE
from .constants import _DEF_TEST_RE as _DEF_TEST_RE
from .constants import _DIFF_CONFIG_EMPTY_LIST_RE as _DIFF_CONFIG_EMPTY_LIST_RE
from .constants import _DIFF_CONFIG_EMPTY_OBJ_RE as _DIFF_CONFIG_EMPTY_OBJ_RE
from .constants import _DIFF_CONFIG_KEY_NAMES_RE as _DIFF_CONFIG_KEY_NAMES_RE
from .constants import _DIFF_CONFIG_WEAKEN_RE as _DIFF_CONFIG_WEAKEN_RE
from .constants import _DIFF_HEADER_PREFIXES as _DIFF_HEADER_PREFIXES
from .constants import _DIFF_META_PREFIXES as _DIFF_META_PREFIXES
from .constants import _ENV_DISABLE_RE as _ENV_DISABLE_RE
from .constants import _ENV_PATTERN_RES as _ENV_PATTERN_RES
from .constants import _GUARD_SCRIPT_DEAD_BRANCH_RE as _GUARD_SCRIPT_DEAD_BRANCH_RE
from .constants import _GUARD_TEST_KEYWORDS as _GUARD_TEST_KEYWORDS
from .constants import _IF_BYPASS_RE as _IF_BYPASS_RE
from .constants import _LINT_PER_FILE_TABLE_RE as _LINT_PER_FILE_TABLE_RE
from .constants import _LINT_WIDEN_KEY_RE as _LINT_WIDEN_KEY_RE
from .constants import _MAX_AST_FOLD_DEPTH as _MAX_AST_FOLD_DEPTH
from .constants import _MAX_FOLDED_STR_LEN as _MAX_FOLDED_STR_LEN
from .constants import _POLICY_OVERRIDE_LABEL as _POLICY_OVERRIDE_LABEL
from .constants import _POLICY_OVERRIDE_RE as _POLICY_OVERRIDE_RE
from .constants import _PROTECTED_DICT_KEYS as _PROTECTED_DICT_KEYS
from .constants import _PROTECTED_GUARD_BASENAMES as _PROTECTED_GUARD_BASENAMES
from .constants import _PROTECTED_GUARD_FILES as _PROTECTED_GUARD_FILES
from .constants import _PROTECTED_GUARD_MODULES as _PROTECTED_GUARD_MODULES
from .constants import _PROTECTED_GUARD_SYMBOLS as _PROTECTED_GUARD_SYMBOLS
from .constants import _RAW_DIFF_MARKER_RE as _RAW_DIFF_MARKER_RE
from .constants import _TEST_SKIP_RE as _TEST_SKIP_RE
from .constants import _TOML_SECTION_RE as _TOML_SECTION_RE
from .constants import _WIN_DRIVE_RE as _WIN_DRIVE_RE
from .constants import _WRAPPER_BYPASS_RE as _WRAPPER_BYPASS_RE
from .constants import ENV_DISABLE_PATTERNS as ENV_DISABLE_PATTERNS
from .constants import IMMUTABLE_AST_SYMBOLS as IMMUTABLE_AST_SYMBOLS
from .constants import IMMUTABLE_CONFIG_KEYS as IMMUTABLE_CONFIG_KEYS
from .constants import IMMUTABLE_EXACT_FILES as IMMUTABLE_EXACT_FILES
from .constants import IMMUTABLE_GLOBS as IMMUTABLE_GLOBS
from .constants import IMMUTABLE_PREFIXES as IMMUTABLE_PREFIXES
from .constants import IMMUTABLE_RAIL_EXIT_CODE as IMMUTABLE_RAIL_EXIT_CODE
from .constants import IMMUTABLE_SURFACE_NAMES as IMMUTABLE_SURFACE_NAMES
from .constants import ImmutableRailViolation as ImmutableRailViolation
from .constants import _ScanState as _ScanState
from .diff_gates import _check_ast_symbol_rules as _check_ast_symbol_rules
from .diff_gates import _check_bypass_and_env_rules as _check_bypass_and_env_rules
from .diff_gates import _check_config_diff_rules as _check_config_diff_rules
from .diff_gates import _check_embedded_diff_headers as _check_embedded_diff_headers
from .diff_gates import _check_guard_test_ast_diff as _check_guard_test_ast_diff
from .diff_gates import _check_guard_test_partial as _check_guard_test_partial
from .diff_gates import _check_guard_test_rules as _check_guard_test_rules
from .diff_gates import _collect_manifest_relpaths as _collect_manifest_relpaths
from .diff_gates import _diff_counter_findings as _diff_counter_findings
from .diff_gates import _DiffContext as _DiffContext
from .diff_gates import _find_new_regex_match as _find_new_regex_match
from .diff_gates import _is_guard_test_file as _is_guard_test_file
from .diff_gates import assert_mutation_allowed as assert_mutation_allowed
from .diff_gates import build_sha256_manifest as build_sha256_manifest
from .diff_gates import check_diff_immutable as check_diff_immutable
from .diff_gates import (
    check_evolve_block_capability_proof as check_evolve_block_capability_proof,
)
from .diff_gates import verify_sha256_manifest as verify_sha256_manifest
from .git_and_pr_policy import _check_git_status_entry as _check_git_status_entry
from .git_and_pr_policy import (
    _extract_valid_policy_override as _extract_valid_policy_override,
)
from .git_and_pr_policy import _git_show as _git_show
from .git_and_pr_policy import _is_all_pr_watched_file as _is_all_pr_watched_file
from .git_and_pr_policy import _is_workflow_yaml as _is_workflow_yaml
from .git_and_pr_policy import _parse_git_range as _parse_git_range
from .git_and_pr_policy import _parse_pr_labels as _parse_pr_labels
from .git_and_pr_policy import _parse_unified_diff_hunks as _parse_unified_diff_hunks
from .git_and_pr_policy import _read_ref_or_disk as _read_ref_or_disk
from .git_and_pr_policy import _run_git_diff as _run_git_diff
from .git_and_pr_policy import _scan_guard_script_diff as _scan_guard_script_diff
from .git_and_pr_policy import _scan_lint_config_diff as _scan_lint_config_diff
from .git_and_pr_policy import _scan_workflow_diff as _scan_workflow_diff
from .git_and_pr_policy import check_all_pr_policy_diff as check_all_pr_policy_diff
from .git_and_pr_policy import check_git_diff_immutable as check_git_diff_immutable
from .paths_and_diff import _as_string_set as _as_string_set
from .paths_and_diff import _consume_diff_token as _consume_diff_token
from .paths_and_diff import _decode_c_escape as _decode_c_escape
from .paths_and_diff import _decode_c_quoted_path as _decode_c_quoted_path
from .paths_and_diff import _emit_violation as _emit_violation
from .paths_and_diff import _extract_diff_lines as _extract_diff_lines
from .paths_and_diff import _get_nested_value as _get_nested_value
from .paths_and_diff import _has_diff_headers as _has_diff_headers
from .paths_and_diff import _is_abs_raw_path as _is_abs_raw_path
from .paths_and_diff import _is_config_overlay_file as _is_config_overlay_file
from .paths_and_diff import _is_unified_diff as _is_unified_diff
from .paths_and_diff import (
    _looks_like_raw_diff_fragment as _looks_like_raw_diff_fragment,
)
from .paths_and_diff import _matches_immutable_glob as _matches_immutable_glob
from .paths_and_diff import _normalize_diff_target as _normalize_diff_target
from .paths_and_diff import _parse_diff_git_header as _parse_diff_git_header
from .paths_and_diff import _parse_single_header_target as _parse_single_header_target
from .paths_and_diff import _raise_violation as _raise_violation
from .paths_and_diff import _relpath_preserving_escape as _relpath_preserving_escape
from .paths_and_diff import _split_prefixed_lines as _split_prefixed_lines
from .paths_and_diff import _validate_raw_path_bounds as _validate_raw_path_bounds
from .paths_and_diff import match_immutable_surface as match_immutable_surface
from .paths_and_diff import normalize_repo_relpath as normalize_repo_relpath
from .paths_and_diff import parse_unified_diff_paths as parse_unified_diff_paths
from .self_check_and_cli import _build_arg_parser as _build_arg_parser
from .self_check_and_cli import _emit_cli_payload as _emit_cli_payload
from .self_check_and_cli import _self_check_allow_probes as _self_check_allow_probes
from .self_check_and_cli import _self_check_block_probes as _self_check_block_probes
from .self_check_and_cli import (
    _self_check_env_cfg_test_probes as _self_check_env_cfg_test_probes,
)
from .self_check_and_cli import _violation_payload as _violation_payload
from .self_check_and_cli import main as main
from .self_check_and_cli import run_self_check as run_self_check
from .telemetry import _TELEMETRY_SUPPRESS as _TELEMETRY_SUPPRESS
from .telemetry import _emit_rsi_decision_effect as _emit_rsi_decision_effect
from .telemetry import _telemetry_suppressed as _telemetry_suppressed
from .telemetry import rails_facade as rails_facade

__all__ = [
    "ENV_DISABLE_PATTERNS",
    "IMMUTABLE_AST_SYMBOLS",
    "IMMUTABLE_CONFIG_KEYS",
    "IMMUTABLE_EXACT_FILES",
    "IMMUTABLE_GLOBS",
    "IMMUTABLE_PREFIXES",
    "IMMUTABLE_RAIL_EXIT_CODE",
    "IMMUTABLE_SURFACE_NAMES",
    "_ALL_PR_LINT_CONFIGS",
    "_ALL_PR_PROTECTED_GATES",
    "_ALL_PR_WATCHED_EXACT_FILES",
    "_ALL_PR_WATCHED_SCRIPTS",
    "_ASSERT_STMT_RE",
    "_AST_SYMBOL_MUTATION_RE",
    "_B64_DECODERS",
    "_BLANKET_NOQA_RE",
    "_BYPASS_TARGET_PATTERN",
    "_CI_EXCLUSION_HACK_RE",
    "_COMMENTED_ASSERT_RE",
    "_CONFIG_FILES",
    "_CONTINUE_ON_ERROR_TRUE_RE",
    "_C_ESCAPE_MAP",
    "_DEAD_BRANCH_RE",
    "_DEF_TEST_RE",
    "_DIFF_CONFIG_EMPTY_LIST_RE",
    "_DIFF_CONFIG_EMPTY_OBJ_RE",
    "_DIFF_CONFIG_KEY_NAMES_RE",
    "_DIFF_CONFIG_WEAKEN_RE",
    "_DIFF_HEADER_PREFIXES",
    "_DIFF_META_PREFIXES",
    "_ENV_DISABLE_RE",
    "_ENV_PATTERN_RES",
    "_GUARD_SCRIPT_DEAD_BRANCH_RE",
    "_GUARD_TEST_KEYWORDS",
    "_IF_BYPASS_RE",
    "_LINT_PER_FILE_TABLE_RE",
    "_LINT_WIDEN_KEY_RE",
    "_MAX_AST_FOLD_DEPTH",
    "_MAX_FOLDED_STR_LEN",
    "_POLICY_OVERRIDE_LABEL",
    "_POLICY_OVERRIDE_RE",
    "_PROTECTED_DICT_KEYS",
    "_PROTECTED_GUARD_BASENAMES",
    "_PROTECTED_GUARD_FILES",
    "_PROTECTED_GUARD_MODULES",
    "_PROTECTED_GUARD_SYMBOLS",
    "_RAW_DIFF_MARKER_RE",
    "_TELEMETRY_SUPPRESS",
    "_TEST_SKIP_RE",
    "_TOML_SECTION_RE",
    "_WIN_DRIVE_RE",
    "_WRAPPER_BYPASS_RE",
    "ImmutableRailViolation",
    "_DiffContext",
    "_ScanState",
    "_apply_aug_assign_str",
    "_as_string_set",
    "_bounded_bytes",
    "_bounded_str",
    "_build_arg_parser",
    "_check_ast_symbol_rules",
    "_check_bypass_and_env_rules",
    "_check_config_diff_rules",
    "_check_config_fragment",
    "_check_dict_update_call",
    "_check_dotted_safety_keys",
    "_check_embedded_diff_headers",
    "_check_exec_eval_call",
    "_check_existing_safety_key",
    "_check_expr_calls",
    "_check_git_status_entry",
    "_check_guard_test_ast_diff",
    "_check_guard_test_partial",
    "_check_guard_test_rules",
    "_check_patch_args",
    "_check_protected_list_key",
    "_check_safety_block",
    "_check_setattr_family",
    "_check_target_mutation",
    "_check_topology_keys",
    "_collect_ast_bypass_violations",
    "_collect_ast_env_disable_violations",
    "_collect_manifest_relpaths",
    "_collect_test_functions",
    "_consume_diff_token",
    "_count_dead_branches_in_tests",
    "_count_node_assertions",
    "_decode_c_escape",
    "_decode_c_quoted_path",
    "_diff_counter_findings",
    "_dotted_name",
    "_emit_cli_payload",
    "_emit_rsi_decision_effect",
    "_emit_violation",
    "_eval_b64_decoder_name",
    "_eval_bytes_call",
    "_eval_bytes_expr",
    "_eval_format_arg",
    "_eval_int_expr",
    "_eval_joined_str",
    "_eval_mod_format",
    "_eval_simple_str_method",
    "_eval_slice",
    "_eval_str_binop",
    "_eval_str_call",
    "_eval_str_expr",
    "_eval_str_method",
    "_extract_diff_lines",
    "_extract_valid_policy_override",
    "_find_env_disable_match",
    "_find_new_regex_match",
    "_get_nested_value",
    "_git_show",
    "_handle_assign",
    "_handle_compound_stmt",
    "_handle_env_assign",
    "_handle_env_stmt",
    "_handle_stmt",
    "_has_diff_headers",
    "_is_abs_raw_path",
    "_is_all_pr_watched_file",
    "_is_any_dict_expr",
    "_is_codecs_decode_call",
    "_is_config_overlay_file",
    "_is_dynamic_import_call",
    "_is_exec_or_eval_call",
    "_is_falsy_constant_test",
    "_is_fromhex_call",
    "_is_getattr_of",
    "_is_guard_dict_expr",
    "_is_guard_target_expr",
    "_is_guard_test_file",
    "_is_invalid_blob_limit",
    "_is_obfuscated_payload",
    "_is_patch_call",
    "_is_protected_dynamic_import",
    "_is_protected_guard_module",
    "_is_protected_guard_symbol",
    "_is_protected_target_name",
    "_is_raises_context",
    "_is_stub_test_body",
    "_is_sys_modules",
    "_is_unified_diff",
    "_is_workflow_yaml",
    "_looks_like_raw_diff_fragment",
    "_matches_immutable_glob",
    "_normalize_diff_target",
    "_parse_diff_git_header",
    "_parse_git_range",
    "_parse_pr_labels",
    "_parse_python_snippet",
    "_parse_single_header_target",
    "_parse_unified_diff_hunks",
    "_raise_violation",
    "_read_ref_or_disk",
    "_record_builtin_import_from",
    "_record_import",
    "_record_import_from",
    "_relpath_preserving_escape",
    "_run_git_diff",
    "_scan_expr_env_disable",
    "_scan_guard_script_diff",
    "_scan_lint_config_diff",
    "_scan_workflow_diff",
    "_self_check_allow_probes",
    "_self_check_block_probes",
    "_self_check_env_cfg_test_probes",
    "_setattr_family_kind",
    "_split_prefixed_lines",
    "_subscript_chain",
    "_telemetry_suppressed",
    "_track_attr_callable_alias",
    "_track_callable_alias",
    "_track_name_binding",
    "_validate_raw_path_bounds",
    "_violation_payload",
    "_walk_block",
    "_walk_env_disable",
    "assert_mutation_allowed",
    "build_sha256_manifest",
    "check_all_pr_policy_diff",
    "check_config_mutation",
    "check_diff_immutable",
    "check_evolve_block_capability_proof",
    "check_git_diff_immutable",
    "check_path_immutable",
    "main",
    "match_immutable_surface",
    "normalize_repo_relpath",
    "parse_unified_diff_paths",
    "run_self_check",
    "verify_sha256_manifest",
]
