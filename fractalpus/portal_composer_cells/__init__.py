"""Cell package for fractalpus.portal_composer."""

from __future__ import annotations

from fractalpus.portal_composer_cells.catalog_specs import (
    _BUILTIN_COMBO_SPECS as _BUILTIN_COMBO_SPECS,
)
from fractalpus.portal_composer_cells.catalog_specs import (
    _DOMAIN_BLUEPRINTS as _DOMAIN_BLUEPRINTS,
)
from fractalpus.portal_composer_cells.cli_format import (
    _build_arg_parser as _build_arg_parser,
)
from fractalpus.portal_composer_cells.cli_format import (
    format_portals_report as format_portals_report,
)
from fractalpus.portal_composer_cells.cli_format import main as main
from fractalpus.portal_composer_cells.combos import (
    _apply_combo_evaluator_result as _apply_combo_evaluator_result,
)
from fractalpus.portal_composer_cells.combos import _goal_to_text as _goal_to_text
from fractalpus.portal_composer_cells.combos import (
    _partition_organs as _partition_organs,
)
from fractalpus.portal_composer_cells.combos import (
    _score_combo_structural as _score_combo_structural,
)
from fractalpus.portal_composer_cells.combos import (
    compose_with_auto_composer as compose_with_auto_composer,
)
from fractalpus.portal_composer_cells.combos import (
    propose_portal_combos as propose_portal_combos,
)
from fractalpus.portal_composer_cells.constants import (
    _BROWSER_TOKENS as _BROWSER_TOKENS,
)
from fractalpus.portal_composer_cells.constants import _CACHE_LOCK as _CACHE_LOCK
from fractalpus.portal_composer_cells.constants import (
    _DESKTOP_TOKENS as _DESKTOP_TOKENS,
)
from fractalpus.portal_composer_cells.constants import (
    _LEGACY_RULE_CANDIDATES as _LEGACY_RULE_CANDIDATES,
)
from fractalpus.portal_composer_cells.constants import (
    _MAX_CACHE_ENTRIES as _MAX_CACHE_ENTRIES,
)
from fractalpus.portal_composer_cells.constants import (
    _MAX_JSONL_TAIL_BYTES as _MAX_JSONL_TAIL_BYTES,
)
from fractalpus.portal_composer_cells.constants import (
    _MAX_SHIFT_CARDS_SCAN as _MAX_SHIFT_CARDS_SCAN,
)
from fractalpus.portal_composer_cells.constants import (
    _MAX_WAVE_PLANS_SCAN as _MAX_WAVE_PLANS_SCAN,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_LINUX_USER_HOME as _RE_LINUX_USER_HOME,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_MAC_USER_HOME as _RE_MAC_USER_HOME,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_POSIX_EXT_BIN as _RE_POSIX_EXT_BIN,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_WIN_APPDATA as _RE_WIN_APPDATA,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_WIN_LOCALAPPDATA as _RE_WIN_LOCALAPPDATA,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_WIN_PROG_FILES as _RE_WIN_PROG_FILES,
)
from fractalpus.portal_composer_cells.constants import (
    _RE_WIN_USER_PROFILE as _RE_WIN_USER_PROFILE,
)
from fractalpus.portal_composer_cells.constants import _SEVERITY_RANK as _SEVERITY_RANK
from fractalpus.portal_composer_cells.constants import (
    _STRUCTURAL_REFLEX_CACHE as _STRUCTURAL_REFLEX_CACHE,
)
from fractalpus.portal_composer_cells.constants import (
    _TOPOLOGY_CAP_KEYS as _TOPOLOGY_CAP_KEYS,
)
from fractalpus.portal_composer_cells.constants import (
    DEFAULT_REFLEX_CAPSULE_MAX_CHARS as DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
)
from fractalpus.portal_composer_cells.constants import (
    DEFAULT_STALE_HOURS as DEFAULT_STALE_HOURS,
)
from fractalpus.portal_composer_cells.constants import ORGAN_STATUSES as ORGAN_STATUSES
from fractalpus.portal_composer_cells.constants import SCHEMA_VERSION as SCHEMA_VERSION
from fractalpus.portal_composer_cells.constants import _apply_limit as _apply_limit
from fractalpus.portal_composer_cells.constants import (
    _discover_auto_composer_catalog as _discover_auto_composer_catalog,
)
from fractalpus.portal_composer_cells.constants import (
    _known_organ_ids as _known_organ_ids,
)
from fractalpus.portal_composer_cells.constants import (
    _load_auto_composer as _load_auto_composer,
)
from fractalpus.portal_composer_cells.constants import (
    _normalize_limit as _normalize_limit,
)
from fractalpus.portal_composer_cells.discovery import (
    discover_live_organs as discover_live_organs,
)
from fractalpus.portal_composer_cells.dormancy import _as_graph_dict as _as_graph_dict
from fractalpus.portal_composer_cells.dormancy import (
    _combos_mentioning as _combos_mentioning,
)
from fractalpus.portal_composer_cells.dormancy import _get_organ_dict as _get_organ_dict
from fractalpus.portal_composer_cells.dormancy import (
    detect_dormant_portals as detect_dormant_portals,
)
from fractalpus.portal_composer_cells.io_utils import (
    _compute_age_hours as _compute_age_hours,
)
from fractalpus.portal_composer_cells.io_utils import (
    _count_jsonl_nonempty_tail as _count_jsonl_nonempty_tail,
)
from fractalpus.portal_composer_cells.io_utils import _format_utc as _format_utc
from fractalpus.portal_composer_cells.io_utils import _max_dt as _max_dt
from fractalpus.portal_composer_cells.io_utils import (
    _module_available as _module_available,
)
from fractalpus.portal_composer_cells.io_utils import _normalize_sep as _normalize_sep
from fractalpus.portal_composer_cells.io_utils import _parse_iso_utc as _parse_iso_utc
from fractalpus.portal_composer_cells.io_utils import _read_json_safe as _read_json_safe
from fractalpus.portal_composer_cells.io_utils import (
    _read_jsonl_tail as _read_jsonl_tail,
)
from fractalpus.portal_composer_cells.io_utils import (
    _replace_prefix_ci as _replace_prefix_ci,
)
from fractalpus.portal_composer_cells.io_utils import (
    _resolve_ops_dir as _resolve_ops_dir,
)
from fractalpus.portal_composer_cells.io_utils import (
    _resolve_timestamp_from_row as _resolve_timestamp_from_row,
)
from fractalpus.portal_composer_cells.io_utils import _safe_mtime_ns as _safe_mtime_ns
from fractalpus.portal_composer_cells.io_utils import (
    _sanitize_path_text as _sanitize_path_text,
)
from fractalpus.portal_composer_cells.io_utils import _sanitize_value as _sanitize_value
from fractalpus.portal_composer_cells.jev_evaluator import (
    build_hosted_jev_evaluator as build_hosted_jev_evaluator,
)
from fractalpus.portal_composer_cells.models import (
    AutonomicReflexCapsule as AutonomicReflexCapsule,
)
from fractalpus.portal_composer_cells.models import DormancyFinding as DormancyFinding
from fractalpus.portal_composer_cells.models import OrganGraph as OrganGraph
from fractalpus.portal_composer_cells.models import OrganNode as OrganNode
from fractalpus.portal_composer_cells.models import PortalCombo as PortalCombo
from fractalpus.portal_composer_cells.models import RepoProfileFacts as RepoProfileFacts
from fractalpus.portal_composer_cells.models import SkillReflexEntry as SkillReflexEntry
from fractalpus.portal_composer_cells.models import (
    SquadRecommendation as SquadRecommendation,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _check_jev_configured as _check_jev_configured,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _classify_gh_outcome_row as _classify_gh_outcome_row,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _discover_browser_binary as _discover_browser_binary,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _discover_gh_binaries as _discover_gh_binaries,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _is_active_overlay as _is_active_overlay,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _is_active_squad as _is_active_squad,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _is_proposed_record as _is_proposed_record,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _read_specialization_snapshot as _read_specialization_snapshot,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _record_has_overlay_injection as _record_has_overlay_injection,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _resolve_shift_dirs as _resolve_shift_dirs,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _scan_recent_json_files as _scan_recent_json_files,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _status_from_receipts as _status_from_receipts,
)
from fractalpus.portal_composer_cells.reflexes import (
    _apply_reflex_evaluator as _apply_reflex_evaluator,
)
from fractalpus.portal_composer_cells.reflexes import (
    _apply_triage_signals_to_portal as _apply_triage_signals_to_portal,
)
from fractalpus.portal_composer_cells.reflexes import _detect_domain as _detect_domain
from fractalpus.portal_composer_cells.reflexes import (
    _get_cached_structural_state as _get_cached_structural_state,
)
from fractalpus.portal_composer_cells.reflexes import (
    _keyword_matches as _keyword_matches,
)
from fractalpus.portal_composer_cells.reflexes import (
    _recommend_squad as _recommend_squad,
)
from fractalpus.portal_composer_cells.reflexes import (
    _reflex_cache_key as _reflex_cache_key,
)
from fractalpus.portal_composer_cells.reflexes import (
    _render_hook_injection_text as _render_hook_injection_text,
)
from fractalpus.portal_composer_cells.reflexes import (
    _select_structural_skills as _select_structural_skills,
)
from fractalpus.portal_composer_cells.reflexes import (
    compose_portal_with_triage_and_oracle as compose_portal_with_triage_and_oracle,
)
from fractalpus.portal_composer_cells.reflexes import (
    select_autonomic_skill_reflexes as select_autonomic_skill_reflexes,
)
from fractalpus.portal_composer_cells.repo_profile import (
    _detect_repo_profile as _detect_repo_profile,
)
from fractalpus.portal_composer_cells.repo_profile import (
    _safe_list_names as _safe_list_names,
)

__all__ = [
    "DEFAULT_REFLEX_CAPSULE_MAX_CHARS",
    "DEFAULT_STALE_HOURS",
    "ORGAN_STATUSES",
    "SCHEMA_VERSION",
    "_BROWSER_TOKENS",
    "_BUILTIN_COMBO_SPECS",
    "_CACHE_LOCK",
    "_DESKTOP_TOKENS",
    "_DOMAIN_BLUEPRINTS",
    "_LEGACY_RULE_CANDIDATES",
    "_MAX_CACHE_ENTRIES",
    "_MAX_JSONL_TAIL_BYTES",
    "_MAX_SHIFT_CARDS_SCAN",
    "_MAX_WAVE_PLANS_SCAN",
    "_RE_LINUX_USER_HOME",
    "_RE_MAC_USER_HOME",
    "_RE_POSIX_EXT_BIN",
    "_RE_WIN_APPDATA",
    "_RE_WIN_LOCALAPPDATA",
    "_RE_WIN_PROG_FILES",
    "_RE_WIN_USER_PROFILE",
    "_SEVERITY_RANK",
    "_STRUCTURAL_REFLEX_CACHE",
    "_TOPOLOGY_CAP_KEYS",
    "AutonomicReflexCapsule",
    "DormancyFinding",
    "OrganGraph",
    "OrganNode",
    "PortalCombo",
    "RepoProfileFacts",
    "SkillReflexEntry",
    "SquadRecommendation",
    "_apply_combo_evaluator_result",
    "_apply_limit",
    "_apply_reflex_evaluator",
    "_apply_triage_signals_to_portal",
    "_as_graph_dict",
    "_build_arg_parser",
    "_check_jev_configured",
    "_classify_gh_outcome_row",
    "_combos_mentioning",
    "_compute_age_hours",
    "_count_jsonl_nonempty_tail",
    "_detect_domain",
    "_detect_repo_profile",
    "_discover_auto_composer_catalog",
    "_discover_browser_binary",
    "_discover_gh_binaries",
    "_format_utc",
    "_get_cached_structural_state",
    "_get_organ_dict",
    "_goal_to_text",
    "_is_active_overlay",
    "_is_active_squad",
    "_is_proposed_record",
    "_keyword_matches",
    "_known_organ_ids",
    "_load_auto_composer",
    "_max_dt",
    "_module_available",
    "_normalize_limit",
    "_normalize_sep",
    "_parse_iso_utc",
    "_partition_organs",
    "_read_json_safe",
    "_read_jsonl_tail",
    "_read_specialization_snapshot",
    "_recommend_squad",
    "_record_has_overlay_injection",
    "_reflex_cache_key",
    "_render_hook_injection_text",
    "_replace_prefix_ci",
    "_resolve_ops_dir",
    "_resolve_shift_dirs",
    "_resolve_timestamp_from_row",
    "_safe_list_names",
    "_safe_mtime_ns",
    "_sanitize_path_text",
    "_sanitize_value",
    "_scan_recent_json_files",
    "_score_combo_structural",
    "_select_structural_skills",
    "_status_from_receipts",
    "build_hosted_jev_evaluator",
    "compose_portal_with_triage_and_oracle",
    "compose_with_auto_composer",
    "detect_dormant_portals",
    "discover_live_organs",
    "format_portals_report",
    "main",
    "propose_portal_combos",
    "select_autonomic_skill_reflexes",
]
